"""P1.2 plot instances, exclusive groups, independent branches and replays.

All tests run in an isolated temporary room (see ``world_plot_delivery_support``)
with the real tick/scenario/plot services.  They lock the new semantics:

* a recurring event kind (world war) is instantiated per occurrence
  (``world-war#1`` / ``world-war#2``) with participants and the previous
  instance's aftermath; no global "already happened" lock prevents a second
  occurrence;
* mutual-exclusion groups let only one sibling succeed; a failed sibling does
  not lock the group;
* independent probability branches are not turned into an exclusive group;
* cancel / defer / substitute / parent-failure branches and replay/restart
  idempotency still hold.
"""
from __future__ import annotations

import random

import pytest

from world_plot_delivery_support import (
    NOW,
    broadcasts,
    card_texts,
    close_connection,
    count,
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
)
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import world_plot_instances as inst_db
from ifrontier.infra.sqlite.db import room_id_var
from ifrontier.services import world_facts


def _svc(store, news):
    return world_facts.WorldFactsService(event_store=store, news_service=news)


# ---------------------------------------------------------------------------
# 1. Repeated same-kind events: one event instance per occurrence
# ---------------------------------------------------------------------------


def test_two_world_war_instances_are_independent(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "two-wars") as room:
        store, news, engine = make_engine()
        svc = _svc(store, news)
        record_fact(svc, "world:war:1:trigger", occurred_at=t(10), now=t(11))
        make_card(
            "scn:war:1",
            scheduled_at=t(100),
            kind="WORLD_EVENT",
            text="North and South declare war (first occurrence).",
            symbols=[],
            tags=["scenario", "world_war"],
            world_v1={"world_fact": {"fact_key": "world:war:1:trigger", "status": ["OCCURRED"]}},
            plot_candidate={
                "candidate_id": "plot:war:1",
                "premises": [
                    {"type": "fact_occurred", "fact_key": "world:war:1:trigger"},
                ],
                "instance": {
                    "template_key": "world-war",
                    "instance_id": "world-war#1",
                    "participants": ["polity:north", "polity:south"],
                    "occurred_fact_key": "world:war:1:began",
                    "aftermath_fact_key": "world:war:1:armistice",
                },
            },
        )
        make_card(
            "scn:war:2",
            scheduled_at=t(200),
            kind="WORLD_EVENT",
            text="East and West declare a second war.",
            symbols=[],
            tags=["scenario", "world_war"],
            world_v1={"world_fact": {"fact_key": "world:war:2:trigger", "status": ["OCCURRED"]}},
            plot_candidate={
                "candidate_id": "plot:war:2",
                "premises": [
                    {"type": "fact_occurred", "fact_key": "world:war:1:began"},
                    {"type": "fact_occurred", "fact_key": "world:war:1:armistice"},
                    {"type": "fact_occurred", "fact_key": "world:war:2:trigger"},
                ],
                "instance": {
                    "template_key": "world-war",
                    "instance_id": "world-war#2",
                    "participants": ["polity:east", "polity:west"],
                    "aftermath_of": "world-war#1",
                    "occurred_fact_key": "world:war:2:began",
                    "aftermath_fact_key": "world:war:2:armistice",
                },
            },
        )

        # Tick before the first event: embedded candidates are auto-registered,
        # neither war has published yet.
        tick(engine, t(50))
        assert card_texts("scn:war:1") == [] and card_texts("scn:war:2") == []
        assert {c["candidate_id"] for c in svc.evaluate_candidates(now=t(51))} == {
            "plot:war:1",
            "plot:war:2",
        }

        record_fact(svc, "world:war:1:began", occurred_at=t(90), now=t(91))
        tick(engine, t(100))
        assert card_texts("scn:war:1") == ["North and South declare war (first occurrence)."]
        assert card_texts("scn:war:2") == []
        instances = inst_db.list_instances(template_key="world-war")
        # Both authored occurrences are registered, but only the first one has
        # occurred; the second instance is still planned and shares no lock.
        assert [(i["instance_id"], i["participants"], i["aftermath_of"]) for i in instances] == [
            ("world-war#1", ["polity:north", "polity:south"], None),
            ("world-war#2", ["polity:east", "polity:west"], "world-war#1"),
        ]
        assert instances[1]["status"] == "PLANNED"

        # Aftermath of the first war and a new trigger decide the second one.
        record_fact(svc, "world:war:1:armistice", occurred_at=t(140), now=t(141))
        record_fact(svc, "world:war:2:trigger", occurred_at=t(150), now=t(151))
        tick(engine, t(160))
        assert card_texts("scn:war:2") == []
        tick(engine, t(200))
        assert card_texts("scn:war:2") == ["East and West declare a second war."]
        record_fact(svc, "world:war:2:began", occurred_at=t(200), now=t(201))
        record_fact(svc, "world:war:2:armistice", occurred_at=t(260), now=t(261))
        tick(engine, t(225))

        # Each occurrence has its own instance, candidate, event stream and
        # card; the second one did not overwrite or swallow the first.
        instances = inst_db.list_instances(template_key="world-war")
        assert [(i["instance_id"], i["sequence"], i["participants"], i["aftermath_of"]) for i in instances] == [
            ("world-war#1", 1, ["polity:north", "polity:south"], None),
            ("world-war#2", 2, ["polity:east", "polity:west"], "world-war#1"),
        ]
        assert [i["status"] for i in instances] == ["OCCURRED", "OCCURRED"]
        assert {i["occurred_fact_key"] for i in instances} == {
            "world:war:1:began",
            "world:war:2:began",
        }
        evaluations = {c["candidate_id"]: c for c in svc.evaluate_candidates(now=t(226))}
        assert evaluations["plot:war:1"]["outcome"] == "SUCCESS"
        assert evaluations["plot:war:2"]["outcome"] == "SUCCESS"
        assert evaluations["plot:war:2"]["instance"]["aftermath_of"] == "world-war#1"
        aftermath = evaluations["plot:war:2"]["instance"]["aftermath"]
        assert aftermath["instance_id"] == "world-war#1"
        assert aftermath["occurred_fact_key"] == "world:war:1:began"
        assert aftermath["occurred_fact_state"] in {"UNDISCLOSED", "PUBLISHED"}
        assert plot_events("plot:war:1")[-1]["outcome"] == "SUCCESS"
        assert plot_events("plot:war:2")[-1]["outcome"] == "SUCCESS"
        assert plot_events("plot:war:1")[-1]["instance_id"] == "world-war#1"
        assert plot_events("plot:war:2")[-1]["instance_id"] == "world-war#2"
        assert len(broadcasts()) == 2
        assert len(feed_texts()) == 2

        # Restart: same instances/outcomes, no duplicate publication or events.
        baseline = {
            "variants": count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL"),
            "broadcasts": count(
                "SELECT COUNT(*) FROM events WHERE event_type IN "
                "('news.broadcasted','EventType.NEWS_BROADCASTED')"
            ),
            "plot_events": count(
                "SELECT COUNT(*) FROM events WHERE event_type = ?",
                (world_facts.PLOT_OUTCOME_EVENT,),
            ),
            "instances": count("SELECT COUNT(*) FROM world_plot_instances"),
        }
        close_connection(room)
        init_schema()
        store2, news2, engine2 = make_engine()
        tick(engine2, t(230))
        assert {
            "variants": count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL"),
            "broadcasts": count(
                "SELECT COUNT(*) FROM events WHERE event_type IN "
                "('news.broadcasted','EventType.NEWS_BROADCASTED')"
            ),
            "plot_events": count(
                "SELECT COUNT(*) FROM events WHERE event_type = ?",
                (world_facts.PLOT_OUTCOME_EVENT,),
            ),
            "instances": count("SELECT COUNT(*) FROM world_plot_instances"),
        } == baseline
        assert inst_db.list_instances(template_key="world-war")[1]["aftermath_of"] == "world-war#1"


def test_instance_registration_is_idempotent_and_conflict_checked(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "instances") as room:
        store, news, _engine = make_engine()
        svc = _svc(store, news)
        make_card("scn:inst:a", scheduled_at=t(100), world_v1=None)
        make_card("scn:inst:b", scheduled_at=t(100), world_v1=None)
        make_card("scn:inst:c", scheduled_at=t(100), world_v1=None)
        make_card("scn:inst:d", scheduled_at=t(100), world_v1=None)
        first = svc.register_candidate(
            card_id="scn:inst:a",
            candidate_id="plot:inst:a",
            premises=[],
            exclusive_group="group-a",
            instance={
                "template_key": "world-war",
                "instance_id": "world-war#1",
                "participants": ["polity:north", "polity:south"],
                "occurred_fact_key": "world:war:1:began",
            },
            now=t(1),
        )
        assert first["instance"]["instance_id"] == "world-war#1"
        assert first["exclusive_group"] == "group-a"
        again = svc.register_candidate(
            card_id="scn:inst:a",
            candidate_id="plot:inst:a",
            premises=[],
            exclusive_group="group-a",
            instance={
                "template_key": "world-war",
                "instance_id": "world-war#1",
                "participants": ["polity:north", "polity:south"],
                "occurred_fact_key": "world:war:1:began",
            },
            now=t(2),
        )
        assert again["instance"]["instance_id"] == "world-war#1"
        assert count("SELECT COUNT(*) FROM world_plot_instances") == 1

        # Same instance id with different participants must not silently merge.
        with pytest.raises(world_facts.WorldFactError):
            svc.register_candidate(
                card_id="scn:inst:b",
                candidate_id="plot:inst:b",
                premises=[],
                instance={
                    "template_key": "world-war",
                    "instance_id": "world-war#1",
                    "participants": ["polity:other"],
                },
                now=t(3),
            )
        # Unknown aftermath instance is rejected.
        with pytest.raises(world_facts.WorldFactError):
            svc.register_candidate(
                card_id="scn:inst:b",
                candidate_id="plot:inst:b",
                premises=[],
                instance={
                    "template_key": "world-war",
                    "instance_id": "world-war#9",
                    "aftermath_of": "world-war#404",
                },
                now=t(3),
            )

        # Auto-numbering: omitted instance_id allocates the next sequence.
        second = svc.register_candidate(
            card_id="scn:inst:c",
            candidate_id="plot:inst:c",
            premises=[],
            instance={
                "template_key": "ceasefire",
                "participants": ["polity:a", "polity:b"],
            },
            now=t(4),
        )
        third = svc.register_candidate(
            card_id="scn:inst:d",
            candidate_id="plot:inst:d",
            premises=[],
            instance={
                "template_key": "ceasefire",
                "participants": ["polity:c"],
                "aftermath_of": second["instance"]["instance_id"],
            },
            now=t(5),
        )
        assert second["instance"]["instance_id"] == "ceasefire#1"
        assert third["instance"]["instance_id"] == "ceasefire#2"
        assert third["instance"]["aftermath_of"] == "ceasefire#1"
        assert [i["instance_id"] for i in inst_db.list_instances(template_key="ceasefire")] == [
            "ceasefire#1",
            "ceasefire#2",
        ]


# ---------------------------------------------------------------------------
# 2. Exclusive outcome groups
# ---------------------------------------------------------------------------


def _choice_card(card_id, fact_key, text, group="war-outcome"):
    return make_card(
        card_id,
        scheduled_at=t(100),
        kind="WORLD_EVENT",
        text=text,
        symbols=["AAA"],
        world_v1={"world_fact": {"fact_key": fact_key, "status": ["OCCURRED"]}},
        plot_candidate={
            "candidate_id": f"plot:{card_id}",
            "premises": [{"type": "fact_occurred", "fact_key": fact_key}],
            "exclusive_group": group,
        },
    )


def test_exclusive_group_same_tick_only_one_branch_succeeds(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "exclusive-ok") as room:
        store, news, engine = make_engine()
        svc = _svc(store, news)
        record_fact(svc, "world:choice:north", occurred_at=t(10), now=t(11))
        record_fact(svc, "world:choice:south", occurred_at=t(10), now=t(11))
        _choice_card("scn:choice:a", "world:choice:north", "North pact signed.")
        _choice_card("scn:choice:b", "world:choice:south", "South pact signed.")

        # Both candidates are READY before the tick, yet the same tick must not
        # publish both siblings.
        tick(engine, t(101))
        assert card_texts("scn:choice:a") == ["North pact signed."]
        assert card_texts("scn:choice:b") == []
        assert news_db.get_scenario_state("scn:choice:a") == {
            "scenario_outcome": "SUCCESS",
            "is_suppressed": False,
        }
        assert news_db.get_scenario_state("scn:choice:b") == {
            "scenario_outcome": "SUPPRESSED",
            "is_suppressed": True,
        }
        assert feed_texts() == ["North pact signed."]
        loser_events = plot_events("plot:scn:choice:b")
        assert [e["outcome"] for e in loser_events][-1] == "CANCELLED"
        assert "EXCLUSIVE_GROUP_SELECTED" in loser_events[-1]["reasons"]
        assert "WINNER:plot:scn:choice:a" in loser_events[-1]["reasons"]
        assert loser_events[-1]["exclusive_group"] == "war-outcome"
        settled = scenario_events("news.scenario.settled", "scn:choice:b")
        assert settled and settled[-1]["outcome"] == "SUPPRESSED"

        # Later tick syncs the winner and never duplicates the loser cancellation.
        tick(engine, t(110))
        evaluations = {c["candidate_id"]: c for c in svc.evaluate_candidates(now=t(111))}
        assert evaluations["plot:scn:choice:a"]["outcome"] == "SUCCESS"
        assert evaluations["plot:scn:choice:b"]["outcome"] == "CANCELLED"
        assert [e["outcome"] for e in plot_events("plot:scn:choice:b")].count("CANCELLED") == 1
        baseline = (
            count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL"),
            count("SELECT COUNT(*) FROM events WHERE event_type = ?", (world_facts.PLOT_OUTCOME_EVENT,)),
        )
        tick(engine, t(120))
        assert (
            count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL"),
            count("SELECT COUNT(*) FROM events WHERE event_type = ?", (world_facts.PLOT_OUTCOME_EVENT,)),
        ) == baseline
        assert card_texts("scn:choice:b") == []


def test_exclusive_group_failure_does_not_lock_sibling(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "exclusive-fail") as room:
        store, news, engine = make_engine()
        svc = _svc(store, news)
        make_card(
            "scn:choice:a",
            scheduled_at=t(100),
            kind="RUMOR",
            text="North pact signed.",
            symbols=["AAA"],
            activation_prob=0.0,
            failure_outcome={"text": "North pact collapsed; talks adjourned."},
            plot_candidate={
                "candidate_id": "plot:scn:choice:a",
                "premises": [],
                "exclusive_group": "war-outcome",
            },
        )
        _choice_card("scn:choice:b", "world:choice:south", "South pact signed.")
        record_fact(svc, "world:choice:south", occurred_at=t(10), now=t(11))

        tick(engine, t(101))
        assert news_db.get_scenario_state("scn:choice:a")["scenario_outcome"] == "FAILURE"
        assert card_texts("scn:choice:a") == ["North pact collapsed; talks adjourned."]
        assert news_db.get_scenario_state("scn:choice:b")["scenario_outcome"] == "SUCCESS"
        assert card_texts("scn:choice:b") == ["South pact signed."]
        assert "North pact signed." not in feed_texts()
        tick(engine, t(110))
        evaluations = {c["candidate_id"]: c for c in svc.evaluate_candidates(now=t(111))}
        assert evaluations["plot:scn:choice:a"]["outcome"] == "FAILURE"
        assert evaluations["plot:scn:choice:b"]["outcome"] == "SUCCESS"
        assert "EXCLUSIVE_GROUP_SELECTED" not in " ".join(
            plot_events("plot:scn:choice:b")[-1].get("reasons") or []
        )


# ---------------------------------------------------------------------------
# 3. Independent probability branches
# ---------------------------------------------------------------------------


def test_independent_probability_children_are_not_mutually_exclusive(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "independent") as room:
        _store, _news, engine = make_engine()
        for card_id in ("scn:prob:a", "scn:prob:b", "scn:prob:c"):
            make_card(
                card_id,
                scheduled_at=t(100),
                kind="RUMOR",
                text=f"{card_id} happened",
                symbols=["AAA"],
                activation_prob=0.4,
                failure_outcome={"text": f"{card_id} did not happen"},
            )
        values = iter([0.1, 0.9, 0.2])
        monkeypatch.setattr(random, "random", lambda: next(values))
        tick(engine, t(101))
        assert news_db.get_scenario_state("scn:prob:a")["scenario_outcome"] == "SUCCESS"
        assert news_db.get_scenario_state("scn:prob:b")["scenario_outcome"] == "FAILURE"
        assert news_db.get_scenario_state("scn:prob:c")["scenario_outcome"] == "SUCCESS"
        assert card_texts("scn:prob:a") == ["scn:prob:a happened"]
        assert card_texts("scn:prob:b") == ["scn:prob:b did not happen"]
        assert card_texts("scn:prob:c") == ["scn:prob:c happened"]


def test_independent_probability_children_can_all_fail(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "independent-fail") as room:
        _store, _news, engine = make_engine()
        for card_id in ("scn:prob:a", "scn:prob:b", "scn:prob:c"):
            make_card(
                card_id,
                scheduled_at=t(100),
                kind="RUMOR",
                text=f"{card_id} happened",
                symbols=["AAA"],
                activation_prob=0.4,
                failure_outcome={"text": f"{card_id} did not happen"},
            )
        values = iter([0.9, 0.9, 0.9])
        monkeypatch.setattr(random, "random", lambda: next(values))
        tick(engine, t(101))
        for card_id in ("scn:prob:a", "scn:prob:b", "scn:prob:c"):
            assert news_db.get_scenario_state(card_id)["scenario_outcome"] == "FAILURE"
            assert card_texts(card_id) == [f"{card_id} did not happen"]


# ---------------------------------------------------------------------------
# 4. Cancel / defer / substitute / parent-failure branches
# ---------------------------------------------------------------------------


def test_cancel_defer_and_substitute_branches(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "branches") as room:
        store, news, engine = make_engine()
        svc = _svc(store, news)
        record_fact(svc, "world:branch:x", occurred_at=t(10), now=t(11))
        record_fact(svc, "world:branch:z", occurred_at=t(10), now=t(11))
        record_fact(svc, "world:branch:y", occurred_at=t(30), now=t(31))

        # CANCEL: a premise already false cancels the branch before its card.
        make_card(
            "scn:branch:cancel",
            scheduled_at=t(100),
            text="Branch X claim",
            plot_candidate={
                "candidate_id": "plot:branch:cancel",
                "premises": [{"type": "fact_not_occurred", "fact_key": "world:branch:x"}],
                "on_premise_failure": "CANCEL",
            },
        )
        # DEFER: premise stays undecided at schedule; the card is moved and then
        # succeeds once the fact is published.
        make_card(
            "scn:branch:defer",
            scheduled_at=t(100),
            text="Branch Y claim",
            plot_candidate={
                "candidate_id": "plot:branch:defer",
                "premises": [{"type": "fact_published", "fact_key": "world:branch:y"}],
                "on_premise_failure": "DEFER",
                "defer_seconds": 20,
                "deadline_at": t(160),
            },
        )
        # SUBSTITUTE: missing fact at deadline; the real occurred Z is named as
        # the replacement reference, never a fabricated transaction.
        make_card(
            "scn:branch:sub",
            scheduled_at=t(120),
            text="Branch missing claim",
            plot_candidate={
                "candidate_id": "plot:branch:sub",
                "premises": [{"type": "fact_occurred", "fact_key": "world:branch:missing"}],
                "on_premise_failure": "SUBSTITUTE",
                "substitute_fact_key": "world:branch:z",
                "deadline_at": t(120),
            },
        )
        tick(engine, t(100))
        assert news_db.get_scenario_state("scn:branch:cancel") == {
            "scenario_outcome": "SUPPRESSED",
            "is_suppressed": True,
        }
        assert card_texts("scn:branch:cancel") == []
        cancel_eval = {c["candidate_id"]: c for c in svc.evaluate_candidates(now=t(101))}["plot:branch:cancel"]
        assert cancel_eval["outcome"] == "CANCELLED"
        assert "PREMISE_INVALIDATED" in cancel_eval["reasons"]
        # Deferral moves the card from t=100 to t=120 without emitting it.
        assert news_db.get_main_card("scn:branch:defer").scheduled_at == t(120).isoformat()
        assert card_texts("scn:branch:defer") == []
        # The substitute card is not due yet at t=100.
        assert card_texts("scn:branch:sub") == []

        publish_fact(svc, "world:branch:y", at=t(110), summary="Branch Y published")
        tick(engine, t(120))
        assert card_texts("scn:branch:defer") == ["Branch Y claim"]
        assert news_db.get_scenario_state("scn:branch:defer")["scenario_outcome"] == "SUCCESS"
        assert card_texts("scn:branch:sub") == []
        sub_eval = {c["candidate_id"]: c for c in svc.evaluate_candidates(now=t(121))}["plot:branch:sub"]
        assert sub_eval["outcome"] == "SUBSTITUTED"
        assert "SUBSTITUTED_BY_OCCURRED_FACT" in sub_eval["reasons"]
        assert sub_eval["substitute_fact_key"] == "world:branch:z"
        assert sub_eval["substitute_record_id"]
        assert news_db.get_scenario_state("scn:branch:sub") == {
            "scenario_outcome": "SUPPRESSED",
            "is_suppressed": True,
        }
        tick(engine, t(130))
        defer_eval = {c["candidate_id"]: c for c in svc.evaluate_candidates(now=t(131))}["plot:branch:defer"]
        assert defer_eval["outcome"] == "SUCCESS"


def test_parent_failure_emits_alternative_and_blocks_child(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "parent-fail") as room:
        store, news, engine = make_engine()
        svc = _svc(store, news)
        record_fact(svc, "world:branch:w", occurred_at=t(10), now=t(11))
        make_card(
            "scn:parent",
            scheduled_at=t(90),
            kind="RUMOR",
            text="Parent success",
            world_v1={"excludes_world_fact": {"fact_key": "world:branch:w", "status": ["OCCURRED"]}},
            failure_outcome={"text": "Parent alternative: the deal was called off."},
            plot_candidate={"candidate_id": "plot:parent", "premises": []},
        )
        make_card(
            "scn:child",
            scheduled_at=t(100),
            kind="RUMOR",
            text="Child success",
            parent_card_id="scn:parent",
            plot_candidate={"candidate_id": "plot:child", "premises": []},
        )
        tick(engine, t(101))
        assert news_db.get_scenario_state("scn:parent")["scenario_outcome"] == "FAILURE"
        assert card_texts("scn:parent") == ["Parent alternative: the deal was called off."]
        assert news_db.get_scenario_state("scn:child") == {
            "scenario_outcome": "SUPPRESSED",
            "is_suppressed": True,
        }
        assert card_texts("scn:child") == []
        tick(engine, t(110))
        evaluations = {c["candidate_id"]: c for c in svc.evaluate_candidates(now=t(111))}
        assert evaluations["plot:parent"]["outcome"] == "FAILURE"
        assert evaluations["plot:child"]["outcome"] == "CANCELLED"
        assert "PARENT_FAILED" in evaluations["plot:child"]["reasons"]
        child_events = plot_events("plot:child")
        assert child_events[-1]["outcome"] == "CANCELLED"
        assert "PARENT_FAILED" in child_events[-1]["reasons"]
        assert "Child success" not in feed_texts()
