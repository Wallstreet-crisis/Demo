"""P1 acceptance scenarios: six port-accident paths, market feedback and replay.

Every test runs against a real SQLite room database in ``tmp_path`` with real
services (``WorldFactsService``, ``NewsService``, ``NewsTickEngine``,
``ContractService``, the matching engine and the company-fact store).  The only
test doubles are offline common-bot decision stubs and an injected broadcast
failure/crash used to prove retry/recovery.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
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
from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.infra.sqlite.securities import get_security
from ifrontier.services import scenario_rules, world_facts
from ifrontier.services.company_facts import (
    SOURCE_CONFIRMED_WORLD_EVENT as COMPANY_SOURCE_WORLD_EVENT,
    record_company_fact,
)
from ifrontier.services.news import NewsService
from ifrontier.services.news_tick import NewsTickEngine

from world_facts_test_support import *  # noqa: F401,F403

# ---------------------------------------------------------------------------
# 4-9. Six port-accident acceptance cases
# ---------------------------------------------------------------------------


def _register_two_branches(
    svc,
    *,
    now: datetime,
    halt_mode: str = "CANCEL",
    halt_substitute: str | None = None,
    deadline_at: datetime | None = None,
):
    svc.register_candidate(
        card_id=HALT_CARD,
        candidate_id="plot:halt",
        premises=[
            _fact_occurred(ACCIDENT_KEY),
            _fact_not_occurred(BACKUP_KEY),
            _company_operating(),
        ],
        on_premise_failure=halt_mode,
        substitute_fact_key=halt_substitute,
        deadline_at=deadline_at,
        now=now,
    )
    svc.register_candidate(
        card_id=BACKUP_CARD,
        candidate_id="plot:backup",
        premises=[
            _fact_occurred(ACCIDENT_KEY),
            _fact_occurred(BACKUP_KEY),
            _company_operating(),
        ],
        deadline_at=deadline_at,
        now=now,
    )


def _evaluation_map(svc, at: datetime) -> dict[str, dict]:
    return {item["candidate_id"]: item for item in svc.evaluate_candidates(now=at)}


def test_case_a_operating_company_secures_backup_capacity(tmp_path, monkeypatch):
    with _isolated_room(tmp_path, monkeypatch, "case-a") as room:
        store, news, engine = _engine()
        svc = world_facts.WorldFactsService(event_store=store, news_service=news)
        _card(HALT_CARD, scheduled_at=_t(120), world_v1=_halt_world(), text=HALT_TEXT,
              failure_outcome={"text": HALT_AVERTED_TEXT})
        _card(BACKUP_CARD, scheduled_at=_t(120), world_v1=_backup_world(), text=BACKUP_TEXT)
        _register_two_branches(
            svc, now=_t(2), halt_mode="SUBSTITUTE", halt_substitute=BACKUP_KEY
        )
        # Accident happens internally; company remains operating.
        _record_accident(svc, occurred_at=_t(20), now=_t(21))
        _tick(engine, _t(60))
        assert _feed_texts() == []
        assert svc.get_fact_state(ACCIDENT_KEY, as_of=_t(61), audience="public") == "ABSENT"
        assert svc.get_fact_state(BACKUP_KEY, as_of=_t(61), audience="internal") == "ABSENT"
        eval60 = _evaluation_map(svc, _t(61))
        assert eval60["plot:halt"]["decision"] == "WAIT" and eval60["plot:backup"]["decision"] == "WAIT"
        assert companies.current_company("AAA")["state"] == "OPERATING"

        # A real settled contract supplies backup capacity; a fake receipt is rejected.
        contract_id, settled_event_id = _settle_backup_contract()
        with pytest.raises(world_facts.InvalidWorldFactEvidenceError):
            svc.record_fact(
                BACKUP_KEY, kind="CAPACITY", subject="company:AAA", occurred_at=_t(70),
                scope=["company:AAA", "port:harbor-7"],
                source_type=world_facts.SOURCE_CONTRACT_RECEIPT,
                source_ref="receipt:not-real", now=_t(72),
            )
        backup_fact = _record_backup(
            svc, contract_id=contract_id, settled_event_id=settled_event_id,
            occurred_at=_t(70), now=_t(72),
        )
        assert backup_fact.current_status == "UNDISCLOSED"
        backup_pub = svc.publish_fact(
            BACKUP_KEY, disclosed_at=_t(80), now=_t(80), summary=BACKUP_SUMMARY
        )
        assert backup_pub.status == "PUBLISHED"
        access_before = (get_security("AAA").status, companies.current_company("AAA")["state"])
        activity_before = _activity_snapshot()

        # Failure branch premise invalidated: substituted by the real occurred
        # fact, never published as a shutdown report and never creating a trade.
        _tick(engine, _t(90))
        halt_eval = _evaluation_map(svc, _t(91))["plot:halt"]
        assert halt_eval["decision"] == "SUBSTITUTED" and halt_eval["outcome"] == "SUBSTITUTED"
        assert halt_eval["substitute_fact_key"] == BACKUP_KEY
        assert halt_eval["substitute_record_id"] == backup_fact.record_id
        assert "SUBSTITUTED_BY_OCCURRED_FACT" in halt_eval["reasons"]
        assert news_db.get_scenario_state(HALT_CARD) == {
            "scenario_outcome": "SUPPRESSED",
            "is_suppressed": True,
        }
        assert _card_texts(HALT_CARD) == []
        assert _card_texts(BACKUP_CARD) == []
        assert all(HALT_TEXT not in text and HALT_AVERTED_TEXT not in text for text in _feed_texts())
        dec = scenario_rules.evaluate_scenario_card(news_db.get_main_card(HALT_CARD), now=_t(91))
        assert dec.action == "failure" and dec.reason == "EXCLUDED_WORLD_FACT_PRESENT"

        _publish_accident(svc, at=_t(100))
        _tick(engine, _t(120))
        _tick(engine, _t(125))
        texts = _feed_texts()
        assert any(ACCIDENT_SUMMARY in text for text in texts)
        assert any(BACKUP_SUMMARY in text for text in texts)
        assert any(BACKUP_TEXT in text for text in texts)
        assert all(HALT_TEXT not in text and HALT_AVERTED_TEXT not in text for text in texts)
        assert _card_texts(HALT_CARD) == []
        assert _card_texts(BACKUP_CARD) == [BACKUP_TEXT]
        final_eval = _evaluation_map(svc, _t(126))
        assert final_eval["plot:backup"]["decision"] == "SUCCESS"
        assert final_eval["plot:backup"]["outcome"] == "SUCCESS"
        assert final_eval["plot:halt"]["outcome"] == "SUBSTITUTED"

        # Operating facts/history untouched; the plot did not invent a transaction.
        assert (get_security("AAA").status, companies.current_company("AAA")["state"]) == access_before
        assert access_before == ("TRADABLE", "OPERATING")
        accident_view = svc.get_fact(ACCIDENT_KEY, audience="host", observer="host:scenario")
        assert accident_view["version"] == 1 and accident_view["status"] == "PUBLISHED"
        assert accident_view["occurred_at"] == _t(20).isoformat()
        assert accident_view["attributes"]["severity"] == "major"
        history = svc.list_fact_history(ACCIDENT_KEY, audience="host", observer="host:scenario")
        assert [(h["version"], h["record_status"]) for h in history] == [(1, "OCCURRED")]
        assert _activity_snapshot() == activity_before
        assert _count("SELECT COUNT(*) FROM contracts WHERE contract_id = ?", (contract_id,)) == 1
        assert get_snapshot("user:aaa").cash == 995.0  # only the real contract moved money


def test_case_b_operating_company_without_backup_halts(tmp_path, monkeypatch):
    with _isolated_room(tmp_path, monkeypatch, "case-b") as room:
        store, news, engine = _engine()
        svc = world_facts.WorldFactsService(event_store=store, news_service=news)
        _card(HALT_CARD, scheduled_at=_t(120), world_v1=_halt_world(), text=HALT_TEXT,
              failure_outcome={"text": HALT_AVERTED_TEXT})
        _card(BACKUP_CARD, scheduled_at=_t(120), world_v1=_backup_world(), text=BACKUP_TEXT)
        _register_two_branches(svc, now=_t(2))
        _record_accident(svc, occurred_at=_t(20), now=_t(21))
        _tick(engine, _t(60))
        assert _feed_texts() == []
        assert _evaluation_map(svc, _t(61))["plot:halt"]["decision"] == "WAIT"
        _publish_accident(svc, at=_t(70))
        activity_before = _activity_snapshot()
        _tick(engine, _t(120))
        _tick(engine, _t(125))
        texts = _feed_texts()
        assert any(ACCIDENT_SUMMARY in text for text in texts)
        assert any(HALT_TEXT in text for text in texts)
        assert all(BACKUP_TEXT not in text for text in texts)
        assert _card_texts(HALT_CARD) == [HALT_TEXT]
        assert _card_texts(BACKUP_CARD) == []
        assert news_db.get_scenario_state(BACKUP_CARD) == {
            "scenario_outcome": "SUPPRESSED",
            "is_suppressed": True,
        }
        final_eval = _evaluation_map(svc, _t(126))
        assert final_eval["plot:halt"]["outcome"] == "SUCCESS"
        assert final_eval["plot:backup"]["outcome"] == "CANCELLED"
        assert "FACT_NOT_OCCURRED_BY_DEADLINE" in final_eval["plot:backup"]["reasons"]
        assert svc.get_fact_state(BACKUP_KEY, as_of=_t(126), audience="internal") == "ABSENT"
        assert companies.current_company("AAA")["state"] == "OPERATING"
        assert svc.get_fact_state(ACCIDENT_KEY, as_of=_t(126), audience="public") == "PUBLISHED"
        assert _activity_snapshot() == activity_before


def test_case_c_company_exited_before_accident_cancels_all_its_plots(tmp_path, monkeypatch):
    with _isolated_room(tmp_path, monkeypatch, "case-c") as room:
        store, news, engine = _engine()
        svc = world_facts.WorldFactsService(event_store=store, news_service=news)
        exit_result = record_company_fact(
            event_id="world:aaa:exit-before-accident",
            source_type=COMPANY_SOURCE_WORLD_EVENT,
            company_id="issuer:AAA",
            symbol="AAA",
            state="EXITED",
            occurred_at=_t(10),
            reason="Confirmed exit before the port accident",
            now=_t(10),
        )
        assert exit_result.applied is True
        assert companies.current_company("AAA")["state"] == "EXITED"
        assert get_security("AAA").status == "HALTED"

        _card(HALT_CARD, scheduled_at=_t(80), world_v1=_halt_world(), text=HALT_TEXT)
        _card(BACKUP_CARD, scheduled_at=_t(80), world_v1=_backup_world(), text=BACKUP_TEXT)
        # A legacy card with no world_v1 condition is still cancelled through the
        # plot candidate registry (the old P4 gap: exited issuer must not publish).
        _card(OLD_CARD, scheduled_at=_t(80), world_v1=None, text=OLD_TEXT)
        _register_two_branches(svc, now=_t(2))
        svc.register_candidate(
            card_id=OLD_CARD,
            candidate_id="plot:old",
            premises=[_fact_occurred(ACCIDENT_KEY), _company_operating()],
            now=_t(2),
        )
        # The accident still happens and may be reported; it never revives the company.
        accident = _record_accident(svc, occurred_at=_t(20), now=_t(21))
        _publish_accident(svc, at=_t(40))
        activity_before = _activity_snapshot()
        _tick(engine, _t(60))
        _tick(engine, _t(80))
        for card_id, candidate_id in (
            (HALT_CARD, "plot:halt"),
            (BACKUP_CARD, "plot:backup"),
            (OLD_CARD, "plot:old"),
        ):
            assert news_db.get_scenario_state(card_id) == {
                "scenario_outcome": "SUPPRESSED",
                "is_suppressed": True,
            }, card_id
            assert _card_texts(card_id) == [], card_id
            item = _evaluation_map(svc, _t(81))[candidate_id]
            assert item["outcome"] == "CANCELLED", candidate_id
            assert "COMPANY_EXITED" in item["reasons"], candidate_id
        texts = _feed_texts()
        assert any(ACCIDENT_SUMMARY in text for text in texts)
        assert all(
            marker not in text
            for text in texts
            for marker in (HALT_TEXT, BACKUP_TEXT, OLD_TEXT)
        )
        # History: exit and accident are both retained; the plot created nothing.
        assert [h["state"] for h in companies.list_company_history("AAA")] == [
            "OPERATING",
            "EXITED",
        ]
        assert accident.current_status == "UNDISCLOSED"
        assert svc.get_fact_state(ACCIDENT_KEY, as_of=_t(82), audience="public") == "PUBLISHED"
        assert svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(82))["version"] == 1
        assert _activity_snapshot() == activity_before


def _run_market_variant(tmp_path, monkeypatch, *, price: float, label: str) -> dict:
    with _isolated_room(tmp_path, monkeypatch, label) as room:
        store, news, _engine_obj = _engine()
        svc = world_facts.WorldFactsService(event_store=store, news_service=news)
        _make_trades(price)
        market_before = _market_rows()
        company_before = companies.list_company_history("AAA")
        # Market movement alone creates no world fact / operating state.
        assert svc.list_visible_facts(audience="host", observer="host:scenario") == []
        assert companies.current_company("AAA")["state"] == "OPERATING"
        accident = _record_accident(svc, occurred_at=_t(20), now=_t(21))
        published = svc.publish_fact(
            ACCIDENT_KEY, disclosed_at=_t(30), now=_t(30),
            summary=ACCIDENT_SUMMARY, market_symbol="AAA",
        )
        assert published.status == "PUBLISHED"
        public_fact = svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(31))
        card = news_db.get_main_card(published.card_id)
        text = _card_texts(published.card_id)[0]
        market_after = _market_rows()
        return {
            "price": price,
            "text": text,
            "truth": card.truth_payload,
            "public_fact": public_fact,
            "market_before": market_before,
            "market_after": market_after,
            "market_reference": public_fact["market_reference"],
            "accident_state": svc.get_fact_state(ACCIDENT_KEY, as_of=_t(32), audience="public"),
            "accident_history": svc.list_fact_history(
                ACCIDENT_KEY, audience="host", observer="host:scenario"
            ),
            "accident_occurred_at": accident.fact["occurred_at"],
            "accident_attributes": accident.fact["attributes"],
            "accident_evidence": accident.fact["evidence"],
            "company_state": companies.current_company("AAA")["state"],
            "company_history": [h["state"] for h in companies.list_company_history("AAA")],
            "company_history_before": [h["state"] for h in company_before],
            "host_fact_keys": [
                f["fact_key"]
                for f in svc.list_visible_facts(audience="host", observer="host:scenario")
            ],
            "feed_texts": _feed_texts(),
        }


def test_case_d_same_accident_different_market_trades_reference_only(tmp_path, monkeypatch):
    up = _run_market_variant(tmp_path, monkeypatch, price=12.0, label="case-d-up")
    down = _run_market_variant(tmp_path, monkeypatch, price=8.0, label="case-d-down")

    # Real matched prices are quoted with source and time; they change the
    # public description but not the operating facts.
    for result, expected in ((up, 12.0), (down, 8.0)):
        ref = result["market_reference"]
        assert result["accident_state"] == "PUBLISHED"
        assert result["company_state"] == "OPERATING"
        assert result["accident_attributes"] == {"port": "harbor-7", "severity": "major"}
        assert result["accident_evidence"]["internal_marker"] == INTERNAL_ACCIDENT_MARKER
        assert result["host_fact_keys"] == [ACCIDENT_KEY]
        assert result["market_before"] == result["market_after"]
        assert result["company_history"] == result["company_history_before"]
        assert [(h["version"], h["record_status"], h["relation"]) for h in result["accident_history"]] == [
            (1, "OCCURRED", "NEW")
        ]
        assert ref["symbol"] == "AAA"
        assert ref["source"] == "market_trades" and ref["authority"] == "matching_engine"
        assert ref["read_only"] is True and ref["reference_only"] is True
        assert ref["operating_inference"] == "NONE"
        assert ref["last_price"] == expected
        assert ref["previous_price"] == 10.0
        assert ref["change_pct"] == pytest.approx((expected - 10.0) / 10.0)
        assert ref["as_of"] == _t(30).isoformat()
        # The referenced trade is a real market_trades row, not a fabricated print.
        assert ref["last_trade_event_id"] in {row[0] for row in result["market_after"]}
        assert ref["last_trade_at"] == result["market_after"][-1][3]
        assert ref["trades"][-1]["event_id"] == ref["last_trade_event_id"]
        assert result["truth"]["market_reference"]["last_trade_event_id"] == ref["last_trade_event_id"]
        assert f"last matched price {expected:g}" in result["text"]
        assert "no operating inference is drawn" in result["text"]
        assert "no divergence with operating facts is resolved" in result["text"]
        assert f"{ref['change_pct']:+.2%}" in result["text"]
        assert any(ACCIDENT_SUMMARY in t for t in result["feed_texts"])

    # Different matching outcomes change only the market description; the
    # accident fact, company state and history are identical across worlds.
    assert up["market_reference"]["last_price"] != down["market_reference"]["last_price"]
    assert up["text"] != down["text"]
    assert up["truth"]["market_reference"] != down["truth"]["market_reference"]
    assert up["market_reference"]["change_pct"] > 0 > down["market_reference"]["change_pct"]
    for field in ("accident_state", "accident_occurred_at", "accident_attributes",
                  "accident_evidence", "company_state", "company_history", "host_fact_keys"):
        assert up[field] == down[field], field
    assert [(h["version"], h["record_status"]) for h in up["accident_history"]] == [
        (h["version"], h["record_status"]) for h in down["accident_history"]
    ]
    # A diverging market move is reported alongside the accident, never used to
    # erase the accident or rewrite a price.
    assert "Price data is a factual reference only" in up["text"]
    assert "no operating inference is drawn" in up["text"]
    assert "company is healthy" not in up["text"].lower()
    assert "operating condition improved" not in up["text"].lower()


def test_case_e_accident_occurred_but_undisclosed_has_minimal_public_scope(
    tmp_path, monkeypatch
):
    with _isolated_room(tmp_path, monkeypatch, "case-e") as room:
        store, news, engine = _engine()
        svc = world_facts.WorldFactsService(event_store=store, news_service=news)
        _card(
            PUBLIC_CARD, scheduled_at=_t(60),
            world_v1={"world_fact": {"fact_key": ACCIDENT_KEY, "status": ["PUBLISHED"]}},
            text=PUBLIC_TEXT,
        )
        svc.register_candidate(
            card_id=PUBLIC_CARD, candidate_id="plot:public",
            premises=[{"type": "fact_published", "fact_key": ACCIDENT_KEY}],
            on_premise_failure="DEFER", defer_seconds=20, deadline_at=_t(100), now=_t(2),
        )
        _record_accident(svc, occurred_at=_t(20), now=_t(21))

        # While the accident is undisclosed, the public branch defers instead of
        # revealing it; public/player readers see nothing.
        _tick(engine, _t(60))
        assert news_db.get_main_card(PUBLIC_CARD).scheduled_at == _t(80).isoformat()
        assert world_facts_db.get_plot_candidate("plot:public")["outcome"] == "DEFERRED"
        assert _feed_texts() == []
        assert svc.list_visible_facts(audience="public", as_of=_t(61)) == []
        assert svc.list_visible_facts(audience="player", observer="user:alice", as_of=_t(61)) == []
        assert svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(61)) is None
        assert svc.get_fact_state(ACCIDENT_KEY, as_of=_t(61), audience="internal") == "UNDISCLOSED"
        internal = svc.get_fact(ACCIDENT_KEY, audience="host", observer="host:scenario", as_of=_t(61))
        assert internal["status"] == "UNDISCLOSED" and internal["happened"] is True
        assert internal["scope"] == ["port:harbor-7", "company:AAA"]
        assert internal["visibility"] == "INTERNAL"
        for observer in ("user:alice", "bot:ret:1"):
            with pytest.raises(world_facts.WorldFactAccessError):
                svc.get_fact(ACCIDENT_KEY, audience="internal", observer=observer, as_of=_t(61))
        assert _card_texts(PUBLIC_CARD) == []

        _tick(engine, _t(80))
        assert news_db.get_main_card(PUBLIC_CARD).scheduled_at == _t(100).isoformat()
        assert _feed_texts() == []
        assert svc.get_fact_state(ACCIDENT_KEY, as_of=_t(85), audience="public") == "ABSENT"
        assert world_facts_db.get_plot_candidate("plot:public")["defer_count"] == 2

        # Only an explicit approved publication makes the fact public.
        _publish_accident(svc, at=_t(90), summary="Harbor 7 accident confirmed by port authority")
        assert svc.get_fact_state(ACCIDENT_KEY, as_of=_t(91), audience="public") == "PUBLISHED"
        assert len(_feed_texts()) == 1
        assert "Harbor 7 accident confirmed by port authority" in _feed_texts()[0]

        _tick(engine, _t(100))
        _tick(engine, _t(105))
        assert _card_texts(PUBLIC_CARD) == [PUBLIC_TEXT]
        texts = _feed_texts()
        assert any("Harbor 7 accident confirmed by port authority" in text for text in texts)
        assert any(PUBLIC_TEXT in text for text in texts)
        final_eval = _evaluation_map(svc, _t(106))["plot:public"]
        assert final_eval["decision"] == "SUCCESS" and final_eval["outcome"] == "SUCCESS"
        outcomes = [event["outcome"] for event in _plot_events("plot:public")]
        assert outcomes.count("DEFERRED") == 2 and outcomes[-1] == "SUCCESS"
        # The occurrence record itself is still a single append-only version.
        history = svc.list_fact_history(ACCIDENT_KEY, audience="host", observer="host:scenario")
        assert [(h["version"], h["record_status"]) for h in history] == [(1, "OCCURRED")]


def test_case_f_future_candidate_accident_never_reads_or_publishes_as_occurred(
    tmp_path, monkeypatch
):
    with _isolated_room(tmp_path, monkeypatch, "case-f") as room:
        store, news, engine = _engine()
        svc = world_facts.WorldFactsService(event_store=store, news_service=news)
        candidate = svc.record_candidate(
            ACCIDENT_KEY, kind="ACCIDENT", subject="port:harbor-7", planned_at=_t(100),
            scope=["port:harbor-7", "company:AAA"],
            evidence={"internal_marker": "PLAN_SECRET_2a"}, source_ref="host:plan:accident",
            now=_t(1),
        )
        assert candidate.current_status == "CANDIDATE"
        _card(
            HALT_CARD, scheduled_at=_t(60),
            world_v1={
                "world_fact": {"fact_key": ACCIDENT_KEY, "status": ["OCCURRED"]},
                "company_state": {"symbol": "AAA", "state": "OPERATING"},
            },
            text=HALT_TEXT,
        )
        _card(
            PROBE_CARD, scheduled_at=_t(60),
            world_v1={"world_fact": {"fact_key": ACCIDENT_KEY, "status": ["OCCURRED"]}},
            text=PROBE_TEXT,
        )
        svc.register_candidate(
            card_id=HALT_CARD, candidate_id="plot:halt",
            premises=[_fact_occurred(ACCIDENT_KEY), _company_operating()], now=_t(2),
        )

        # Before the plan's time the future outcome is invisible to public/player
        # readers and unauthorized observers; nothing publishes.
        _tick(engine, _t(30))
        assert _feed_texts() == []
        assert _card_texts(HALT_CARD) == [] and _card_texts(PROBE_CARD) == []
        assert svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(31)) is None
        assert svc.get_fact_state(ACCIDENT_KEY, as_of=_t(31), audience="public") == "ABSENT"
        assert svc.list_visible_facts(audience="player", observer="user:alice", as_of=_t(31)) == []
        assert svc.get_fact_state(ACCIDENT_KEY, as_of=_t(31), audience="internal") == "CANDIDATE"
        internal = svc.get_fact(ACCIDENT_KEY, audience="host", observer="host:scenario", as_of=_t(31))
        assert internal["status"] == "CANDIDATE" and internal["as_candidate"] is True
        assert internal["planned_at"] == _t(100).isoformat()
        assert internal["occurred_at"] is None
        with pytest.raises(world_facts.WorldFactAccessError):
            svc.get_fact(ACCIDENT_KEY, audience="internal", observer="user:alice", as_of=_t(31))
        with pytest.raises(world_facts.WorldFactStateError):
            svc.publish_fact(ACCIDENT_KEY, disclosed_at=_t(40), now=_t(40), summary="future leak")
        assert _evaluation_map(svc, _t(31))["plot:halt"]["decision"] == "WAIT"

        # At the branch deadline the accident has not occurred: the branch and
        # the direct world_v1 probe both fail closed and never publish.
        _tick(engine, _t(60))
        assert _card_texts(HALT_CARD) == [] and _card_texts(PROBE_CARD) == []
        assert _feed_texts() == []
        assert news_db.get_scenario_state(HALT_CARD)["scenario_outcome"] == "SUPPRESSED"
        assert news_db.get_scenario_state(PROBE_CARD)["scenario_outcome"] == "SUPPRESSED"
        halt_eval = _evaluation_map(svc, _t(61))["plot:halt"]
        assert halt_eval["outcome"] == "CANCELLED"
        assert "FACT_NOT_OCCURRED_BY_DEADLINE" in halt_eval["reasons"]
        assert svc.get_fact_state(ACCIDENT_KEY, as_of=_t(61), audience="internal") == "CANDIDATE"

        # Passing the planned time does not silently turn a candidate into truth.
        _tick(engine, _t(100))
        assert svc.get_fact_state(ACCIDENT_KEY, as_of=_t(101), audience="internal") == "CANDIDATE"
        assert svc.get_fact(ACCIDENT_KEY, audience="public", as_of=_t(101)) is None
        assert _feed_texts() == []
        history = svc.list_fact_history(ACCIDENT_KEY, audience="host", observer="host:scenario")
        assert [(h["version"], h["record_status"], h["relation"]) for h in history] == [
            (1, "CANDIDATE", "NEW")
        ]


# ---------------------------------------------------------------------------
# 10-11. Replay/restart/interruption idempotency
# ---------------------------------------------------------------------------


def test_repeated_tick_restart_and_broadcast_failure_retry_are_idempotent(
    tmp_path, monkeypatch
):
    with _isolated_room(tmp_path, monkeypatch, "idempotent") as room:
        store, news, engine = _engine()
        svc = world_facts.WorldFactsService(event_store=store, news_service=news)
        _record_accident(svc, occurred_at=_t(20), now=_t(21))

        # Broadcast fails after the card/variant/publication were committed;
        # retry reuses the same version and broadcasts exactly once.
        original_broadcast = NewsService.broadcast_variant
        attempts = {"n": 0}

        def flaky_broadcast(self, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("injected broadcast failure")
            return original_broadcast(self, **kwargs)

        monkeypatch.setattr(NewsService, "broadcast_variant", flaky_broadcast)
        first = svc.publish_fact(
            ACCIDENT_KEY, disclosed_at=_t(30), now=_t(30), summary=ACCIDENT_SUMMARY
        )
        assert first.status == "BROADCAST_FAILED" and first.variant_id
        assert len(_card_texts(first.card_id)) == 1
        assert _count("SELECT COUNT(*) FROM events WHERE event_type = ?", ("world.fact.published",)) == 1
        assert _count(
            "SELECT COUNT(*) FROM events WHERE event_type IN "
            "('news.broadcasted','EventType.NEWS_BROADCASTED')"
        ) == 0
        assert _feed_texts() == []

        retry = svc.publish_fact(
            ACCIDENT_KEY, disclosed_at=_t(30), now=_t(32), summary=ACCIDENT_SUMMARY
        )
        assert retry.status == "PUBLISHED" and retry.variant_id == first.variant_id
        assert len(_card_texts(first.card_id)) == 1
        assert _count("SELECT COUNT(*) FROM events WHERE event_type = ?", ("world.fact.published",)) == 1
        assert _count(
            "SELECT COUNT(*) FROM events WHERE event_type IN "
            "('news.broadcasted','EventType.NEWS_BROADCASTED')"
        ) == 1
        assert len(_feed_texts()) == 1 and ACCIDENT_SUMMARY in _feed_texts()[0]
        third = svc.publish_fact(
            ACCIDENT_KEY, disclosed_at=_t(30), now=_t(33), summary=ACCIDENT_SUMMARY
        )
        assert third.status == "ALREADY_PUBLISHED" and third.events == ()
        assert _count(
            "SELECT COUNT(*) FROM events WHERE event_type IN "
            "('news.broadcasted','EventType.NEWS_BROADCASTED')"
        ) == 1

        # Repeated ticks/restart around a scenario decision publish one version,
        # one broadcast, one plot outcome per state transition and no duplicate.
        _card(HALT_CARD, scheduled_at=_t(120), world_v1=_halt_world(), text=HALT_TEXT)
        _card(BACKUP_CARD, scheduled_at=_t(120), world_v1=_backup_world(), text=BACKUP_TEXT)
        _register_two_branches(svc, now=_t(34))
        _tick(engine, _t(60))
        _tick(engine, _t(120))
        _tick(engine, _t(125))
        baseline = {
            "variants": _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL"),
            "broadcasts": _count(
                "SELECT COUNT(*) FROM events WHERE event_type IN "
                "('news.broadcasted','EventType.NEWS_BROADCASTED')"
            ),
            "plot_events": _count(
                "SELECT COUNT(*) FROM events WHERE event_type = ?",
                (world_facts.PLOT_OUTCOME_EVENT,),
            ),
        }
        assert _card_texts(HALT_CARD) == [HALT_TEXT]
        assert _card_texts(BACKUP_CARD) == []
        assert _evaluation_map(svc, _t(126))["plot:halt"]["outcome"] == "SUCCESS"
        assert _evaluation_map(svc, _t(126))["plot:backup"]["outcome"] == "CANCELLED"
        _tick(engine, _t(125))
        _tick(engine, _t(126))
        assert {
            "variants": _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL"),
            "broadcasts": _count(
                "SELECT COUNT(*) FROM events WHERE event_type IN "
                "('news.broadcasted','EventType.NEWS_BROADCASTED')"
            ),
            "plot_events": _count(
                "SELECT COUNT(*) FROM events WHERE event_type = ?",
                (world_facts.PLOT_OUTCOME_EVENT,),
            ),
        } == baseline
        assert _card_texts(HALT_CARD) == [HALT_TEXT]

        # Restart: a fresh store/service/engine converges to the same state and
        # never re-emits the already-decided scenario or publication.
        close_connection(room)
        init_schema()
        store2, news2, engine2 = _engine()
        svc2 = world_facts.WorldFactsService(event_store=store2, news_service=news2)
        assert svc2.get_fact_state(ACCIDENT_KEY, as_of=_t(127), audience="public") == "PUBLISHED"
        restart_result = _tick(engine2, _t(130))
        assert restart_result["spawned_events"] == []
        assert _card_texts(HALT_CARD) == [HALT_TEXT]
        assert _evaluation_map(svc2, _t(131))["plot:halt"]["outcome"] == "SUCCESS"
        direct = svc2.advance_plot(now=_t(135), event_store=store2)
        assert direct["events"] == [] and direct["cancelled"] == []
        assert {
            "variants": _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL"),
            "broadcasts": _count(
                "SELECT COUNT(*) FROM events WHERE event_type IN "
                "('news.broadcasted','EventType.NEWS_BROADCASTED')"
            ),
            "plot_events": _count(
                "SELECT COUNT(*) FROM events WHERE event_type = ?",
                (world_facts.PLOT_OUTCOME_EVENT,),
            ),
        } == baseline


def test_interrupted_scenario_publication_recovers_without_duplicate(tmp_path, monkeypatch):
    with _isolated_room(tmp_path, monkeypatch, "recovery") as room:
        store, news, engine = _engine()
        svc = world_facts.WorldFactsService(event_store=store, news_service=news)
        _record_accident(svc, occurred_at=_t(20), now=_t(21))
        svc.record_fact(
            BACKUP_KEY, kind="CAPACITY", subject="company:AAA", occurred_at=_t(30),
            scope=["company:AAA"], source_ref="host:backup:recovery", now=_t(31),
        )
        _card(
            BACKUP_CARD, scheduled_at=_t(120), world_v1=_backup_world(),
            text=BACKUP_TEXT, kind="RUMOR",
        )
        svc.register_candidate(
            card_id=BACKUP_CARD, candidate_id="plot:backup",
            premises=[
                _fact_occurred(ACCIDENT_KEY),
                _fact_occurred(BACKUP_KEY),
                _company_operating(),
            ],
            now=_t(2),
        )
        _tick(engine, _t(60))
        assert _card_texts(BACKUP_CARD) == []
        assert _evaluation_map(svc, _t(61))["plot:backup"]["decision"] == "READY"

        # Crash after the success version is written but before its outcome is
        # marked.  A retry tick must recover the single version, not emit again.
        original_mark = news_db.mark_scenario_outcome
        crashed = {"raised": False}

        def flaky_mark(card_id, outcome):
            if not crashed["raised"] and card_id == BACKUP_CARD and outcome == "SUCCESS":
                crashed["raised"] = True
                raise RuntimeError("injected crash before outcome mark")
            return original_mark(card_id, outcome)

        monkeypatch.setattr(news_db, "mark_scenario_outcome", flaky_mark)
        with pytest.raises(RuntimeError):
            _tick(engine, _t(120))
        assert crashed["raised"] is True
        assert _card_texts(BACKUP_CARD) == [BACKUP_TEXT]
        assert news_db.get_scenario_state(BACKUP_CARD)["scenario_outcome"] is None
        assert _settled_events(BACKUP_CARD) == 0

        _tick(engine, _t(121))
        assert _card_texts(BACKUP_CARD) == [BACKUP_TEXT]
        assert news_db.get_scenario_state(BACKUP_CARD) == {
            "scenario_outcome": "SUCCESS",
            "is_suppressed": False,
        }
        assert _settled_events(BACKUP_CARD) == 1
        assert _evaluation_map(svc, _t(122))["plot:backup"]["decision"] == "SUCCESS"
        _tick(engine, _t(122))
        assert _evaluation_map(svc, _t(123))["plot:backup"]["outcome"] == "SUCCESS"
        outcomes = [event["outcome"] for event in _plot_events("plot:backup")]
        assert outcomes.count("SUCCESS") == 1

        # Another tick adds nothing.
        _tick(engine, _t(123))
        assert _card_texts(BACKUP_CARD) == [BACKUP_TEXT]
        assert _settled_events(BACKUP_CARD) == 1
        assert [event["outcome"] for event in _plot_events("plot:backup")].count("SUCCESS") == 1
        assert _count("SELECT COUNT(*) FROM news WHERE card_id = ?", (BACKUP_CARD,)) == 2
