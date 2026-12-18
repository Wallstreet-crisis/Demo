"""P1.2 bankruptcy adaptation, reverse variants and announcement/precedence edges.

These tests run in an isolated temporary room with real company facts, world
facts, news versions and the tick engine.  They cover:

* an exited issuer cannot publish a routine earnings / ordinary operating
  announcement, while old news, accountability, liquidation and substitute
  reports keep working;
* an authored plot candidate can substitute a real occurred fact (liquidation);
* a broadcast of a reverse/mutated version (or a private original) is not the
  card's success broadcast and does not satisfy ``requires_broadcast_card`` or
  start the parent activity window;
* ``report_publication_state`` separates occurrence, published report and the
  exact report version that actually aired, at a point in time;
* legacy ``has_variant`` / ``card_was_broadcast`` no longer make a reverse copy
  look like a settled success or an official announcement.
"""
from __future__ import annotations

import pytest

from world_plot_delivery_support import (
    activity_snapshot,
    card_texts,
    close_connection,
    company_state,
    count,
    exit_company,
    feed_texts,
    init_schema,
    isolated_room,
    make_card,
    make_engine,
    plot_events,
    publish_fact,
    record_fact,
    scenario_events,
    t,
    tick,
    variant_texts,
)
from ifrontier.infra.sqlite import companies
from ifrontier.infra.sqlite import news as news_db
from ifrontier.services import scenario_rules, world_facts, world_plot, world_publication
from ifrontier.services.news import NewsService


def _svc(store, news):
    return world_facts.WorldFactsService(event_store=store, news_service=news)


# ---------------------------------------------------------------------------
# 1. Exited issuer: ordinary earnings / operating announcements are adapted
# ---------------------------------------------------------------------------


def test_exited_issuer_blocks_routine_earnings_and_ordinary_operating_reports(
    tmp_path, monkeypatch
):
    with isolated_room(tmp_path, monkeypatch, "bankrupt-guard") as room:
        store, news, engine = make_engine()
        svc = _svc(store, news)
        exit_company("AAA", at=t(10))
        assert company_state("AAA") == "EXITED"

        # Blocked: a routine earnings release and an ordinary operating update.
        make_card(
            "scn:aaa:earnings",
            scheduled_at=t(100),
            kind="EARNINGS",
            text="AAA reports record quarterly profit.",
            symbols=["AAA"],
            failure_outcome={
                "text": "AAA's scheduled earnings call is cancelled after liquidation; no new results will be issued."
            },
        )
        make_card(
            "scn:aaa:guidance",
            scheduled_at=t(100),
            kind="MAJOR_EVENT",
            text="AAA opens a new factory and raises guidance.",
            symbols=["AAA"],
        )
        # Allowed: old news, accountability, liquidation, substitute reports,
        # a macro story that also affects a live issuer, and a live issuer's own
        # earnings.
        make_card(
            "scn:aaa:old",
            scheduled_at=t(100),
            kind="EARNINGS",
            text="Retrospective: AAA's old results before liquidation.",
            symbols=["AAA"],
            tags=["scenario", "retrospective"],
        )
        make_card(
            "scn:aaa:accountability",
            scheduled_at=t(100),
            kind="MAJOR_EVENT",
            text="Investigation: who approved AAA's final loans?",
            symbols=["AAA"],
            report_semantics="accountability",
        )
        make_card(
            "scn:aaa:liquidation",
            scheduled_at=t(100),
            kind="WORLD_EVENT",
            text="Liquidation notice: AAA assets go to creditors.",
            symbols=["AAA"],
            world_v1={"company_state": {"symbol": "AAA", "state": "EXITED"}},
        )
        make_card(
            "scn:aaa:substitute",
            scheduled_at=t(100),
            kind="MAJOR_EVENT",
            text="Liquidation update: creditors meet next week.",
            symbols=["AAA"],
            tags=["scenario", "liquidation"],
        )
        make_card(
            "scn:macro:war",
            scheduled_at=t(100),
            kind="WORLD_EVENT",
            text="Regional war disrupts markets.",
            symbols=["AAA", "BBB"],
        )
        make_card(
            "scn:bbb:earnings",
            scheduled_at=t(100),
            kind="EARNINGS",
            text="BBB reports record profit.",
            symbols=["BBB"],
        )

        # The guard is narrow and inspectable before the tick.
        guard_expectations = {
            "scn:aaa:earnings": ["AAA"],
            "scn:aaa:guidance": ["AAA"],
            "scn:aaa:old": [],
            "scn:aaa:accountability": [],
            "scn:aaa:liquidation": [],
            "scn:aaa:substitute": [],
            "scn:macro:war": [],
            "scn:bbb:earnings": [],
        }
        for card_id, expected in guard_expectations.items():
            card = news_db.get_main_card(card_id)
            assert scenario_rules.exited_issuer_operating_report(card) == expected, card_id

        before = activity_snapshot()
        history_before = [h["state"] for h in companies.list_company_history("AAA")]
        tick(engine, t(100))
        after_texts = feed_texts()

        # Blocked cards: no success version ever exists.
        assert "AAA reports record quarterly profit." not in " ".join(after_texts)
        assert card_texts("scn:aaa:earnings") == [
            "AAA's scheduled earnings call is cancelled after liquidation; no new results will be issued."
        ]
        assert news_db.get_scenario_state("scn:aaa:earnings")["scenario_outcome"] == "FAILURE"
        assert "AAA opens a new factory and raises guidance." not in " ".join(after_texts)
        assert card_texts("scn:aaa:guidance") == []
        assert news_db.get_scenario_state("scn:aaa:guidance") == {
            "scenario_outcome": "SUPPRESSED",
            "is_suppressed": True,
        }
        assert news_db.get_main_card("scn:aaa:guidance").suppression_reason == "ISSUER_EXITED"
        settled = scenario_events("news.scenario.settled", "scn:aaa:guidance")
        assert settled and settled[-1]["outcome"] == "SUPPRESSED"

        # Allowed reports still publish.
        for text in (
            "Retrospective: AAA's old results before liquidation.",
            "Investigation: who approved AAA's final loans?",
            "Liquidation notice: AAA assets go to creditors.",
            "Liquidation update: creditors meet next week.",
            "Regional war disrupts markets.",
            "BBB reports record profit.",
        ):
            assert any(text in feed for feed in after_texts), text

        # The guard never changes the authoritative company/fact/economic state.
        assert company_state("AAA") == "EXITED"
        assert [h["state"] for h in companies.list_company_history("AAA")] == history_before
        assert activity_snapshot() == before
        assert count("SELECT COUNT(*) FROM world_fact_records") == 0


def test_exited_issuer_candidate_substitutes_real_liquidation_fact(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "bankrupt-substitute") as room:
        store, news, engine = make_engine()
        svc = _svc(store, news)
        exit_company("AAA", at=t(10))
        liquidation = record_fact(
            svc,
            "world:aaa:liquidation",
            occurred_at=t(20),
            now=t(21),
            kind="LIQUIDATION",
            subject="company:AAA",
            scope=["company:AAA"],
            attributes={"liquidator": "court-appointed"},
        )
        published = publish_fact(
            svc,
            "world:aaa:liquidation",
            at=t(30),
            summary="AAA enters liquidation; creditors appointed",
        )
        assert published.status == "PUBLISHED"
        assert any("AAA enters liquidation; creditors appointed" in text for text in feed_texts())

        make_card(
            "scn:aaa:earnings-plan",
            scheduled_at=t(100),
            kind="EARNINGS",
            text="AAA record profit (must not appear).",
            symbols=["AAA"],
            plot_candidate={
                "candidate_id": "plot:aaa:earnings",
                "premises": [{"type": "company_not_exited", "symbol": "AAA"}],
                "on_premise_failure": "SUBSTITUTE",
                "substitute_fact_key": "world:aaa:liquidation",
            },
        )
        before = activity_snapshot()
        tick(engine, t(100))

        # The original earnings node is cancelled and the real occurred
        # liquidation record is named; no earnings text or fabricated fact.
        assert news_db.get_scenario_state("scn:aaa:earnings-plan") == {
            "scenario_outcome": "SUPPRESSED",
            "is_suppressed": True,
        }
        assert card_texts("scn:aaa:earnings-plan") == []
        evaluations = {
            c["candidate_id"]: c for c in svc.evaluate_candidates(now=t(101))
        }
        item = evaluations["plot:aaa:earnings"]
        assert item["outcome"] == "SUBSTITUTED"
        assert "SUBSTITUTED_BY_OCCURRED_FACT" in item["reasons"]
        assert item["substitute_fact_key"] == "world:aaa:liquidation"
        assert item["substitute_record_id"] == liquidation.record_id
        events = plot_events("plot:aaa:earnings")
        assert events[-1]["outcome"] == "SUBSTITUTED"
        assert events[-1]["substitute_record_id"] == liquidation.record_id
        assert "AAA record profit (must not appear)." not in " ".join(feed_texts())
        assert activity_snapshot() == before
        assert company_state("AAA") == "EXITED"
        assert [
            (h["version"], h["record_status"])
            for h in svc.list_fact_history(
                "world:aaa:liquidation", audience="host", observer="host:test"
            )
        ] == [(1, "OCCURRED")]


# ---------------------------------------------------------------------------
# 2. Reverse version is not the success broadcast / official announcement
# ---------------------------------------------------------------------------


def test_reverse_variant_does_not_count_as_success_broadcast_or_start_window(
    tmp_path, monkeypatch
):
    with isolated_room(tmp_path, monkeypatch, "reverse-variant") as room:
        store, news, engine = make_engine()
        make_card(
            "scn:cable",
            scheduled_at=t(100),
            kind="RUMOR",
            text="Original cable report: east branch cut.",
            symbols=["AAA"],
        )
        tick(engine, t(100))
        success_variant = scenario_rules.scenario_success_variant_id("scn:cable")
        assert success_variant
        assert scenario_rules.card_was_broadcast("scn:cable") is False
        assert scenario_rules.card_was_successfully_broadcast("scn:cable") is False

        make_card(
            "scn:cable:dep",
            scheduled_at=t(110),
            kind="RUMOR",
            text="Cable report verified.",
            parent_card_id=None,
            world_v1={"requires_broadcast_card": "scn:cable"},
            failure_outcome={"text": "No verified cable report was broadcast."},
        )
        make_card(
            "scn:cable:child",
            scheduled_at=t(110),
            kind="RUMOR",
            text="Follow-up after a real delivery window.",
            parent_card_id="scn:cable",
            world_v1={"min_window_seconds": 10},
        )

        # A reverse mutation is broadcast before the original success version.
        reverse_variant, _ = news.mutate_variant(
            parent_variant_id=success_variant,
            editor_id="user:alice",
            new_text="Reverse: the cable is fine, nothing was cut.",
            now=t(110),
        )
        news.broadcast_variant(
            variant_id=reverse_variant,
            channel="GLOBAL_MANDATORY",
            visibility_level="NORMAL",
            actor_id="user:alice",
            now=t(110),
        )
        assert scenario_rules.card_was_broadcast("scn:cable", now=t(111)) is True  # legacy semantics
        assert scenario_rules.success_variant_broadcast_at("scn:cable", now=t(111)) is None
        assert scenario_rules.card_was_successfully_broadcast("scn:cable", now=t(111)) is False
        assert scenario_rules.get_parent_activity_start("scn:cable", now=t(111)) is None

        tick(engine, t(110))
        # requires_broadcast_card fails; min_window child waits for a real
        # success-version delivery/broadcast.
        assert news_db.get_scenario_state("scn:cable:dep")["scenario_outcome"] == "FAILURE"
        assert card_texts("scn:cable:dep") == ["No verified cable report was broadcast."]
        assert "Cable report verified." not in " ".join(feed_texts())
        assert card_texts("scn:cable:child") == []
        assert news_db.get_main_card("scn:cable:child").scenario_outcome is None

        # Broadcasting the original success version at t=130 satisfies both.
        news.broadcast_variant(
            variant_id=success_variant,
            channel="GLOBAL_MANDATORY",
            visibility_level="NORMAL",
            actor_id="system",
            now=t(130),
        )
        assert scenario_rules.success_variant_broadcast_at("scn:cable", now=t(131)) == t(130)
        assert scenario_rules.card_was_successfully_broadcast("scn:cable", now=t(131)) is True
        assert scenario_rules.get_parent_activity_start("scn:cable", now=t(131)) == t(130)

        make_card(
            "scn:cable:dep2",
            scheduled_at=t(140),
            kind="RUMOR",
            text="Cable report verified after real broadcast.",
            world_v1={"requires_broadcast_card": "scn:cable"},
            failure_outcome={"text": "Still no verified cable report."},
        )
        tick(engine, t(140))
        assert card_texts("scn:cable:dep2") == ["Cable report verified after real broadcast."]
        assert card_texts("scn:cable:child") == ["Follow-up after a real delivery window."]
        assert news_db.get_scenario_state("scn:cable:child")["scenario_outcome"] == "SUCCESS"

        # A private-only original (delivered, never broadcast) is still not an
        # official announcement.
        make_card(
            "scn:private-only",
            scheduled_at=t(150),
            kind="RUMOR",
            text="Private-only original report.",
            symbols=["AAA"],
        )
        tick(engine, t(150))
        private_variant = scenario_rules.scenario_success_variant_id("scn:private-only")
        assert private_variant
        news.deliver_variant(
            variant_id=private_variant,
            to_player_id="user:alice",
            from_actor_id="system",
            visibility_level="PRIVATE",
            delivery_reason="PRIVATE_SALE",
            now=t(160),
        )
        assert scenario_rules.card_was_broadcast("scn:private-only") is False
        assert scenario_rules.card_was_successfully_broadcast("scn:private-only", now=t(161)) is False
        assert scenario_rules.success_variant_broadcast_at("scn:private-only", now=t(161)) is None


def test_official_publication_state_separates_occurrence_report_and_exact_broadcast(
    tmp_path, monkeypatch
):
    with isolated_room(tmp_path, monkeypatch, "publication-state") as room:
        store, news, _engine = make_engine()
        svc = _svc(store, news)
        key = "world:cable:accident"
        record_fact(
            svc,
            key,
            occurred_at=t(20),
            now=t(21),
            kind="ACCIDENT",
            subject="port:harbor-7",
            scope=["port:harbor-7"],
            attributes={"severity": "major"},
        )

        # Occurred internally, not disclosed yet: happened but no report.
        early = world_publication.report_publication_state(key, as_of=t(25))
        assert early["fact_state"] == "UNDISCLOSED"
        assert early["fact_happened"] is True
        assert early["publications"] == []
        assert len(early["not_yet_public"]) == 0
        assert early["announced"] is False
        # Before occurrence was even recorded, nothing is visible at that cutoff.
        before_occurrence = world_publication.report_publication_state(key, as_of=t(20))
        assert before_occurrence["fact_state"] == "ABSENT"
        assert before_occurrence["fact_happened"] is False

        # First publication attempt: row/card/version exist, broadcast fails.
        original_broadcast = NewsService.broadcast_variant
        attempts = {"n": 0}

        def flaky_broadcast(self, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("injected broadcast failure")
            return original_broadcast(self, **kwargs)

        monkeypatch.setattr(NewsService, "broadcast_variant", flaky_broadcast)
        first = svc.publish_fact(
            key, disclosed_at=t(30), now=t(30), summary="Cable accident report"
        )
        assert first.status == "BROADCAST_FAILED"
        published_state = world_publication.report_publication_state(key, as_of=t(31))
        assert published_state["fact_state"] == "PUBLISHED"
        assert published_state["fact_happened"] is True
        assert len(published_state["publications"]) == 1
        pub = published_state["publications"][0]
        assert pub["status"] == "PUBLISHED_NOT_BROADCAST"
        assert pub["broadcasted"] is False and pub["broadcast_at"] is None
        assert pub["variant_id"] == first.variant_id
        assert published_state["announced"] is False
        assert world_publication.publication_report_broadcasted(key, as_of=t(31)) is False

        # A reverse copy of the report card is broadcast.  It is not the
        # published report version and must not count as the official report.
        reverse_variant, _ = news.mutate_variant(
            parent_variant_id=first.variant_id,
            editor_id="user:alice",
            new_text="Reverse report: no cable damage at all.",
            now=t(35),
        )
        news.broadcast_variant(
            variant_id=reverse_variant,
            channel="GLOBAL_MANDATORY",
            visibility_level="NORMAL",
            actor_id="user:alice",
            now=t(35),
        )
        reverse_state = world_publication.report_publication_state(key, as_of=t(36))
        pub = reverse_state["publications"][0]
        assert pub["status"] == "PUBLISHED_NOT_BROADCAST"
        assert pub["broadcasted"] is False and pub["broadcast_at"] is None
        assert [o["variant_id"] for o in pub["other_variant_broadcasts"]] == [reverse_variant]
        assert reverse_state["announced"] is False
        assert world_publication.publication_report_broadcasted(key, as_of=t(36)) is False
        # The legacy whole-card predicate sees the reverse broadcast; the
        # precise success/official-announcement predicate does not.
        assert scenario_rules.card_was_broadcast(first.card_id, now=t(36)) is True
        assert scenario_rules.card_was_successfully_broadcast(first.card_id, now=t(36)) is False

        # Retry the publication: the exact original version is broadcast once.
        retry = svc.publish_fact(
            key, disclosed_at=t(30), now=t(40), summary="Cable accident report"
        )
        assert retry.status == "PUBLISHED"
        assert retry.variant_id == first.variant_id
        assert attempts["n"] == 3  # failed original, reverse, successful retry
        final_state = world_publication.report_publication_state(key, as_of=t(41))
        pub = final_state["publications"][0]
        assert pub["status"] == "ANNOUNCED"
        assert pub["broadcasted"] is True
        assert pub["broadcast_at"] == t(40).isoformat()
        assert pub["broadcast_count"] == 1
        assert [o["variant_id"] for o in pub["other_variant_broadcasts"]] == [reverse_variant]
        assert final_state["announced"] is True
        assert final_state["announced_publication_ids"] == [first.publication_id]
        assert world_publication.publication_report_broadcasted(key, as_of=t(41)) is True
        # Point in time: before the real broadcast it was still not announced.
        assert world_publication.publication_report_broadcasted(key, as_of=t(39)) is False

        # Original report version and occurrence history are immutable.
        original_text = card_texts(first.card_id)[0]
        assert original_text in feed_texts()
        assert [
            (h["version"], h["record_status"])
            for h in svc.list_fact_history(key, audience="host", observer="host:test")
        ] == [(1, "OCCURRED")]


# ---------------------------------------------------------------------------
# 3. Legacy has_variant does not make a reverse copy a settled success
# ---------------------------------------------------------------------------


def test_has_variant_does_not_turn_reverse_copy_into_success_or_emit_parent(
    tmp_path, monkeypatch
):
    with isolated_room(tmp_path, monkeypatch, "has-variant") as room:
        store, news, engine = make_engine()
        make_card(
            "scn:parent-fake",
            scheduled_at=t(100),
            kind="RUMOR",
            text="Parent real text.",
            symbols=["AAA"],
        )
        # A direct user-authored version with depth 0 is not the scenario's
        # success version.
        news.emit_variant(
            card_id="scn:parent-fake",
            author_id="user:alice",
            text="Fake reverse copy of the parent.",
            now=t(5),
        )
        assert news_db.has_variant("scn:parent-fake") is True
        assert scenario_rules.scenario_success_variant_id("scn:parent-fake") is None
        assert scenario_rules.get_parent_success_state("scn:parent-fake") == "pending"
        assert world_plot._card_state("scn:parent-fake")[0] == "PENDING"

        make_card(
            "scn:child-of-fake",
            scheduled_at=t(100),
            kind="RUMOR",
            text="Child should wait.",
            parent_card_id="scn:parent-fake",
        )
        tick(engine, t(100))
        assert card_texts("scn:child-of-fake") == []
        assert news_db.get_main_card("scn:child-of-fake").scenario_outcome is None

        # A real scenario success version (crash window before the outcome
        # marker) is recognized; the child then proceeds.
        news.emit_variant(
            card_id="scn:parent-fake",
            author_id="system",
            text="Parent real text.",
            now=t(105),
        )
        assert scenario_rules.scenario_success_variant_id("scn:parent-fake")
        assert scenario_rules.get_parent_success_state("scn:parent-fake") == "success"
        assert world_plot._card_state("scn:parent-fake")[0] == "VERSION_ONLY"
        tick(engine, t(110))
        assert card_texts("scn:child-of-fake") == ["Child should wait."]
        assert news_db.get_scenario_state("scn:child-of-fake")["scenario_outcome"] == "SUCCESS"
        # The reverse copy alone never made the parent's own legacy text emit.
        assert "Parent real text." not in card_texts("scn:parent-fake")[:1]
