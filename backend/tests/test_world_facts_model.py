"""P1 world-fact model acceptance: lifecycle, corrections/retractions, world_v1 conditions."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = Path(__file__).resolve().parent
for _path in (str(SRC), str(TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from ifrontier.infra.sqlite import companies, db
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import world_facts as world_facts_db
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.infra.sqlite.securities import upsert_security
from ifrontier.services import scenario_rules, world_facts
from ifrontier.services.news import NewsService
from ifrontier.services.news_tick import NewsTickEngine

from world_facts_test_support import *  # noqa: F401,F403

# ---------------------------------------------------------------------------
# 1. World-fact lifecycle, visibility and access boundaries
# ---------------------------------------------------------------------------


def test_fact_lifecycle_candidate_publication_and_access_boundaries(tmp_path, monkeypatch):
    with _isolated_room(tmp_path, monkeypatch, "lifecycle") as room:
        store, news, _engine_obj = _engine()
        svc = world_facts.WorldFactsService(event_store=store, news_service=news)

        # 1) A future candidate exists only for the host, never as occurred truth.
        candidate = svc.record_candidate(
            ACCIDENT_KEY,
            kind="ACCIDENT",
            subject="port:harbor-7",
            planned_at=_t(100),
            scope=["port:harbor-7", "company:AAA"],
            attributes={"note": "candidate branch"},
            evidence={"internal_marker": "CANDIDATE_SECRET_91"},
            source_ref="host:plan:harbor-7",
            now=_t(1),
        )
        assert candidate.applied is True and candidate.version == 1
        assert candidate.current_status == "CANDIDATE"
        assert svc.get_fact_state(ACCIDENT_KEY, as_of=_t(2), audience="public") == "ABSENT"
        assert (
            svc.get_fact_state(
                ACCIDENT_KEY, as_of=_t(2), audience="player", observer="user:alice"
            )
            == "ABSENT"
        )
        assert (
            svc.get_fact_state(
                ACCIDENT_KEY, as_of=_t(2), audience="internal", observer="host:scenario"
            )
            == "CANDIDATE"
        )
        assert svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(2)) is None
        assert svc.list_visible_facts(audience="player", observer="user:alice", as_of=_t(2)) == []
        host_fact = svc.get_fact(
            ACCIDENT_KEY, audience="host", observer="host:scenario", as_of=_t(2)
        )
        assert host_fact["status"] == "CANDIDATE" and host_fact["as_candidate"] is True
        assert host_fact["visibility"] == "INTERNAL"
        assert host_fact["version"] == 1 and host_fact["planned_at"] == _t(100).isoformat()
        assert host_fact["scope"] == ["port:harbor-7", "company:AAA"]
        assert host_fact["evidence"]["internal_marker"] == "CANDIDATE_SECRET_91"

        # Unauthorized observers cannot ask for the internal/candidate view.
        for observer in ("user:alice", "bot:ret:1", "user:secretary:no-access"):
            with pytest.raises(world_facts.WorldFactAccessError):
                svc.get_fact(ACCIDENT_KEY, audience="internal", observer=observer, as_of=_t(2))
            with pytest.raises(world_facts.WorldFactAccessError):
                svc.get_fact_state(ACCIDENT_KEY, audience="host", observer=observer, as_of=_t(2))
        assert svc.list_fact_history(ACCIDENT_KEY, audience="player", observer="user:alice") == []

        # A candidate cannot be published as an occurred report, and an
        # occurrence cannot be back/future-dated as already happened.
        with pytest.raises(world_facts.WorldFactStateError):
            svc.publish_fact(ACCIDENT_KEY, disclosed_at=_t(30), now=_t(30), summary="candidate leak")
        with pytest.raises(world_facts.WorldFactValidationError):
            svc.record_fact(
                "world:future:test", kind="ACCIDENT", subject="x", occurred_at=_t(200),
                source_ref="host:future", now=_t(2),
            )
        for source in ("MARKET_QUOTE", "TRADE_DIRECTION", "NEWS_TEXT", "SENTIMENT", "LLM_GUESS"):
            with pytest.raises(world_facts.UntrustedWorldFactError):
                svc.record_fact(
                    "world:untrusted:" + source, kind="RESOURCE", subject="company:AAA",
                    occurred_at=_t(5), source_type=source, source_ref="any", now=_t(6),
                )
        with pytest.raises(world_facts.InvalidWorldFactEvidenceError):
            svc.record_fact(
                "world:invented:contract", kind="RESOURCE", subject="company:AAA",
                occurred_at=_t(5), source_type=world_facts.SOURCE_CONTRACT_RECEIPT,
                source_ref="receipt:does-not-exist", now=_t(6),
            )
        assert svc.get_fact("world:invented:contract", audience="host", observer="host:scenario") is None

        # 2) Resolve the candidate into an occurred-but-undisclosed fact.
        original = _record_accident(svc, occurred_at=_t(80), now=_t(81))
        assert original.applied is True and original.version == 2
        assert original.current_status == "UNDISCLOSED"
        assert original.fact["relation"] == "RESOLVES_CANDIDATE"
        assert original.fact["happened"] is True and original.fact["as_candidate"] is False
        assert original.fact["visibility"] == "INTERNAL"
        assert svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(82)) is None
        assert (
            svc.get_fact_state(
                ACCIDENT_KEY, as_of=_t(82), audience="player", observer="user:alice"
            )
            == "ABSENT"
        )
        assert svc.list_visible_facts(audience="player", observer="user:alice", as_of=_t(82)) == []
        assert _feed_texts() == []

        # Replay is idempotent; changed content needs an explicit correction.
        replay = _record_accident(svc, occurred_at=_t(80), now=_t(83))
        assert replay.idempotent is True and replay.applied is False and replay.version == 2
        with pytest.raises(world_facts.WorldFactConflictError):
            svc.record_fact(
                ACCIDENT_KEY, kind="ACCIDENT", subject="port:harbor-7",
                occurred_at=_t(80), scope=["port:harbor-7", "company:AAA"],
                attributes={"port": "harbor-7", "severity": "minor"},
                evidence={"internal_marker": INTERNAL_ACCIDENT_MARKER, "report_source": "harbor-dispatch"},
                source_ref="host:accident:harbor-7", now=_t(84),
            )
        assert svc.get_fact_state(ACCIDENT_KEY, as_of=_t(85), audience="internal") == "UNDISCLOSED"

        # 3) Publish the approved report; earlier cut-offs do not see it.
        published = svc.publish_fact(
            ACCIDENT_KEY, disclosed_at=_t(120), now=_t(120), summary=ACCIDENT_SUMMARY
        )
        assert published.status == "PUBLISHED" and published.relation == "REPORTS"
        assert published.version == 2 and published.variant_id
        assert svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(119)) is None
        public_fact = svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(121))
        assert public_fact["status"] == "PUBLISHED" and public_fact["version"] == 2
        assert public_fact["disclosed_at"] == _t(120).isoformat()
        assert public_fact["news_variant_id"] == published.variant_id
        assert public_fact["relation"] == "REPORTS"
        assert public_fact["market_reference"] == {}
        for forbidden in ("attributes", "evidence", "source_ref", "recorded_at"):
            assert forbidden not in public_fact
        public_blob = json.dumps(public_fact, ensure_ascii=False)
        assert "CANDIDATE_SECRET_91" not in public_blob
        assert INTERNAL_ACCIDENT_MARKER not in public_blob
        assert "host:accident:harbor-7" not in public_blob

        # The public feed only has the public report, without internal fields.
        feed = _feed_texts()
        assert len(feed) == 1 and ACCIDENT_SUMMARY in feed[0]
        card = news_db.get_main_card(published.card_id)
        truth = card.truth_payload
        truth_blob = json.dumps(truth, ensure_ascii=False)
        for secret in (
            INTERNAL_ACCIDENT_MARKER,
            "host:accident:harbor-7",
            "CANDIDATE_SECRET_91",
            ACCIDENT_KEY,
            "source_ref",
        ):
            assert secret not in truth_blob and secret not in feed[0]
        assert truth["public_fact_id"] == public_fact["public_fact_id"]
        assert truth["relation"] == "REPORTS" and truth["version"] == 2
        assert truth["as_candidate"] is False
        assert truth["occurred_at"] == _t(80).isoformat()
        assert truth["disclosed_at"] == _t(120).isoformat()

        # Replay and restart never create a second card/variant/broadcast.
        again = svc.publish_fact(
            ACCIDENT_KEY, disclosed_at=_t(120), now=_t(125), summary=ACCIDENT_SUMMARY
        )
        assert again.status == "ALREADY_PUBLISHED" and again.idempotent is True
        assert again.variant_id == published.variant_id and again.events == ()
        assert _count("SELECT COUNT(*) FROM events WHERE event_type = ?", ("world.fact.published",)) == 1
        assert _count(
            "SELECT COUNT(*) FROM events WHERE event_type IN "
            "('news.broadcasted','EventType.NEWS_BROADCASTED')"
        ) == 1
        variants_before = _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL")
        close_connection(room)
        init_schema()
        store2, news2, _engine2 = _engine()
        svc2 = world_facts.WorldFactsService(event_store=store2, news_service=news2)
        assert svc2.get_fact_state(ACCIDENT_KEY, as_of=_t(126), audience="public") == "PUBLISHED"
        restarted = svc2.publish_fact(
            ACCIDENT_KEY, disclosed_at=_t(120), now=_t(130), summary=ACCIDENT_SUMMARY
        )
        assert restarted.status == "ALREADY_PUBLISHED" and restarted.variant_id == published.variant_id
        assert _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == variants_before
        assert _feed_texts() == feed

        # Append-only history retains the candidate and the resolving occurrence.
        history = svc2.list_fact_history(
            ACCIDENT_KEY, audience="host", observer="host:scenario"
        )
        assert [(h["version"], h["record_status"], h["relation"]) for h in history] == [
            (1, "CANDIDATE", "NEW"),
            (2, "OCCURRED", "RESOLVES_CANDIDATE"),
        ]
        assert [p["relation"] for p in history[1]["publications"]] == ["REPORTS"]
        assert len(svc2.list_fact_history(ACCIDENT_KEY, audience="player", observer="user:alice")) == 1


# ---------------------------------------------------------------------------
# 2. Corrections and retractions keep history and old public views
# ---------------------------------------------------------------------------


def test_correction_and_retraction_keep_history_and_old_public_views(tmp_path, monkeypatch):
    with _isolated_room(tmp_path, monkeypatch, "history") as room:
        store, news, _engine_obj = _engine()
        svc = world_facts.WorldFactsService(event_store=store, news_service=news)
        original = _record_accident(svc, occurred_at=_t(20), now=_t(21))
        first = svc.publish_fact(
            ACCIDENT_KEY, disclosed_at=_t(30), now=_t(30), summary="Initial accident report"
        )
        assert first.status == "PUBLISHED" and first.version == 1
        assert svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(31))["version"] == 1

        # Correction appends version 2; the old public view is unchanged until
        # the correction itself is approved and published.
        corrected = svc.record_fact(
            ACCIDENT_KEY, kind="ACCIDENT", subject="port:harbor-7", occurred_at=_t(20),
            scope=["port:harbor-7", "company:AAA"],
            attributes={"port": "harbor-7", "severity": "minor"},
            evidence={"internal_marker": "CORRECTED_EVIDENCE_8b1"},
            source_ref="host:correction:harbor-7", corrects=True, now=_t(40),
        )
        assert corrected.applied is True and corrected.version == 2
        assert corrected.fact["relation"] == "CORRECTION"
        assert corrected.fact["supersedes_record_id"] == original.record_id
        assert corrected.fact["correction_of_record_id"] == original.record_id
        assert svc.get_fact_state(ACCIDENT_KEY, as_of=_t(41), audience="internal") == "UNDISCLOSED"
        old_public = svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(41))
        assert old_public["version"] == 1 and old_public["relation"] == "REPORTS"
        assert "Initial accident report" in old_public["summary"]
        old_internal = svc.get_fact(ACCIDENT_KEY, audience="internal", as_of=_t(35))
        assert old_internal["version"] == 1 and old_internal["status"] == "PUBLISHED"

        corr_pub = svc.publish_fact(
            ACCIDENT_KEY, disclosed_at=_t(50), now=_t(50),
            summary="Correction: the accident severity was minor",
        )
        assert corr_pub.relation == "CORRECTS" and corr_pub.version == 2
        new_public = svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(51))
        assert new_public["version"] == 2 and new_public["relation"] == "CORRECTS"
        assert "severity was minor" in new_public["summary"]
        assert svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(45))["version"] == 1

        # Retraction appends version 3; public still sees the corrected report
        # until the retraction itself is published.
        retracted = svc.retract_fact(
            ACCIDENT_KEY, reason="Dispatch log showed no accident occurred", now=_t(60)
        )
        assert retracted.current_status == "RETRACTED" and retracted.version == 3
        assert svc.get_fact_state(ACCIDENT_KEY, as_of=_t(61), audience="internal") == "RETRACTED"
        still_public = svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(61))
        assert still_public["status"] == "PUBLISHED" and still_public["version"] == 2
        with pytest.raises(world_facts.WorldFactConflictError):
            svc.record_fact(
                ACCIDENT_KEY, kind="ACCIDENT", subject="port:harbor-7", occurred_at=_t(20),
                scope=["port:harbor-7", "company:AAA"],
                attributes={"port": "harbor-7", "severity": "none"},
                source_ref="host:reopen:harbor-7", now=_t(62),
            )
        ret_pub = svc.publish_fact(
            ACCIDENT_KEY, disclosed_at=_t(70), now=_t(70),
            summary="Retraction: no accident occurred at Harbor 7",
        )
        assert ret_pub.relation == "RETRACTS" and ret_pub.version == 3
        assert svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(71))["status"] == "RETRACTED"
        assert svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(75))["version"] == 3
        # Every earlier public cut-off still sees what was public then.
        assert svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(45))["version"] == 1
        assert svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(55))["relation"] == "CORRECTS"
        assert svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(65))["version"] == 2

        history = svc.list_fact_history(ACCIDENT_KEY, audience="host", observer="host:audit")
        assert [(h["version"], h["record_status"], h["relation"]) for h in history] == [
            (1, "OCCURRED", "NEW"),
            (2, "OCCURRED", "CORRECTION"),
            (3, "RETRACTED", "RETRACTION"),
        ]
        assert history[0]["record_id"] == original.record_id
        assert history[0]["attributes"]["severity"] == "major"
        assert history[1]["attributes"]["severity"] == "minor"
        assert history[2]["attributes"]["reason"] == "Dispatch log showed no accident occurred"
        reports = svc.list_public_reports(ACCIDENT_KEY)
        assert [r["relation"] for r in reports] == ["REPORTS", "CORRECTS", "RETRACTS"]
        assert [r["version"] for r in reports] == [1, 2, 3]
        feed = _feed_texts()
        assert len(feed) == 3 and any("Retraction" in text for text in feed)

        # A candidate can also be withdrawn before it ever happens.
        candidate = svc.record_candidate(
            "world:future:plot", kind="INCIDENT", subject="port:harbor-7",
            planned_at=_t(100), source_ref="host:plan:future", now=_t(80),
        )
        assert candidate.current_status == "CANDIDATE"
        gone = svc.retract_fact(
            "world:future:plot", reason="Branch cancelled before it happened", now=_t(81)
        )
        assert gone.current_status == "RETRACTED"
        assert svc.get_fact_state("world:future:plot", as_of=_t(82), audience="internal") == "RETRACTED"
        assert svc.get_fact("world:future:plot", audience="public", as_of=_t(82)) is None
        future_history = svc.list_fact_history(
            "world:future:plot", audience="host", observer="host:audit"
        )
        assert [(h["version"], h["record_status"]) for h in future_history] == [
            (1, "CANDIDATE"),
            (2, "RETRACTED"),
        ]


# ---------------------------------------------------------------------------
# 3. world_v1 conditions use true/public fact state, fail closed
# ---------------------------------------------------------------------------


def test_world_v1_fact_conditions_fail_closed_and_never_treat_candidate_as_occurred(
    tmp_path, monkeypatch
):
    def _simple(world: dict) -> SimpleNamespace:
        return SimpleNamespace(
            success_criteria={"world_v1": world},
            activation_prob=1.0,
            failure_outcome=None,
            parent_card_id=None,
        )

    with _isolated_room(tmp_path, monkeypatch, "conditions") as room:
        store, news, _engine_obj = _engine()
        svc = world_facts.WorldFactsService(event_store=store, news_service=news)
        key = "world:condition:test"
        occurred_cond = _simple({"world_fact": {"fact_key": key, "status": ["OCCURRED"]}})
        published_cond = _simple({"world_fact": {"fact_key": key, "status": ["PUBLISHED"]}})
        excluded_cond = _simple({"excludes_world_fact": {"fact_key": key, "status": ["OCCURRED"]}})

        # Absent: neither occurred nor published.
        dec = scenario_rules.evaluate_scenario_card(occurred_cond, now=_t(5))
        assert dec.action == "failure" and dec.reason == "WORLD_FACT_NOT_SATISFIED"
        assert scenario_rules.evaluate_scenario_card(excluded_cond, now=_t(5)).action == "success"

        # Candidate: never satisfies an occurred/published condition.
        svc.record_candidate(
            key, kind="INCIDENT", subject="port:harbor-7", planned_at=_t(50),
            source_ref="host:plan:cond", now=_t(1),
        )
        dec = scenario_rules.evaluate_scenario_card(occurred_cond, now=_t(10))
        assert dec.action == "failure" and dec.reason == "WORLD_FACT_NOT_SATISFIED"
        assert scenario_rules.evaluate_scenario_card(published_cond, now=_t(10)).action == "failure"
        assert scenario_rules.evaluate_scenario_card(excluded_cond, now=_t(10)).action == "success"
        # Only an explicit host-side CANDIDATE condition can inspect a plan.
        assert (
            scenario_rules.evaluate_scenario_card(
                _simple({"world_fact": {"fact_key": key, "status": ["CANDIDATE"]}}), now=_t(10)
            ).action
            == "success"
        )

        # Occurred but undisclosed: satisfies "occurred", not "published".
        svc.record_fact(
            key, kind="INCIDENT", subject="port:harbor-7", occurred_at=_t(20),
            source_ref="host:event:cond", now=_t(21),
        )
        assert scenario_rules.evaluate_scenario_card(occurred_cond, now=_t(22)).action == "success"
        dec = scenario_rules.evaluate_scenario_card(excluded_cond, now=_t(22))
        assert dec.action == "failure" and dec.reason == "EXCLUDED_WORLD_FACT_PRESENT"
        assert scenario_rules.evaluate_scenario_card(published_cond, now=_t(22)).action == "failure"
        assert (
            scenario_rules.evaluate_scenario_card(
                _simple({"world_fact": {"fact_key": key}}), now=_t(22)
            ).action
            == "success"
        )

        # Published: both occurred and published conditions hold.
        svc.publish_fact(key, disclosed_at=_t(30), now=_t(30), summary="Condition test report")
        assert scenario_rules.evaluate_scenario_card(published_cond, now=_t(31)).action == "success"
        both = _simple(
            {
                "world_fact": [{"fact_key": key, "status": ["PUBLISHED"]}],
                "excludes_world_fact": {"fact_key": key, "status": ["PUBLISHED"]},
            }
        )
        dec = scenario_rules.evaluate_scenario_card(both, now=_t(31))
        assert dec.action == "failure" and dec.reason == "EXCLUDED_WORLD_FACT_PRESENT"

        # Malformed/unknown conditions and partial failures close safely.
        for bad in (
            {"world_fact": "not-a-dict"},
            {"world_fact": {"fact_key": key, "status": ["BOGUS"]}},
            {"excludes_world_fact": {"fact_key": "", "status": ["OCCURRED"]}},
            {"unknown_condition": 1},
        ):
            dec = scenario_rules.evaluate_scenario_card(_simple(bad), now=_t(32))
            assert dec.action == "failure" and dec.reason == "CONDITION_ERROR"

