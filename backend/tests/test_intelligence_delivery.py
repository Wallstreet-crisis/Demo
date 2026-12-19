"""P1.3 unified intelligence delivery: observers, clue timings and idempotency.

The acceptance story is a construction outage: the repair crew receives the
work order first (with an ordinary player reachable by life-position reserve),
residents get a partial notice, and the public notice is broadcast later.  All
three steps use one authored delivery plan; actual receipts, clue
produced/delivered/effective/published times, observer visibility, fallback /
unfilled reasons, suppression / abort / delay and replay/restart idempotency are
checked against real room SQLite and real ``NewsService`` deliveries.
"""
from __future__ import annotations

import json

import pytest


@pytest.fixture(autouse=True)
def _legacy_news_timing(monkeypatch):
    from news_time_legacy import pin_legacy

    pin_legacy(monkeypatch)

from world_plot_delivery_support import (
    NOW,
    USERS,
    activity_snapshot,
    broadcasts,
    card_texts,
    close_connection,
    count,
    delivery_rows,
    emit_material_card,
    events,
    exit_company,
    feed_texts,
    inbox_variant_ids,
    init_schema,
    isolated_room,
    make_card,
    make_engine,
    record_fact,
    t,
    tick,
    variant_texts,
)
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_delivery as nd_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.ledger import create_account
from ifrontier.services import news_delivery, world_facts
from ifrontier.services.news_delivery import (
    NewsDeliveryConflictError,
    NewsDeliveryValidationError,
    advance_deliveries,
    get_plan_timeline,
    list_observer_receipts,
    observer_can_read_variant,
    register_plan,
)

W_TEXT = "Work order: contractor cut the east branch cable at Harbor 7; repair crew dispatched, ETA 40 minutes."
R_TEXT = "Residents near Harbor 7 report an internet outage; partial notice: east branch affected, repair underway."
P_TEXT = "Public notice: east branch cable damaged at Harbor 7; repair ETA 40 minutes; main trunks intact."


def _svc(store, news):
    return world_facts.WorldFactsService(event_store=store, news_service=news)


def _step(timeline: dict, step_id: str) -> dict:
    for step in timeline["steps"]:
        if step["step_id"] == step_id:
            return step
    raise AssertionError(f"step {step_id!r} not in timeline")


# ---------------------------------------------------------------------------
# 1. Minimum example: construction outage -> work order -> partial -> public
# ---------------------------------------------------------------------------


def test_construction_outage_delivery_chain_and_observer_visibility(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "harbor-outage") as room:
        store, news, engine = make_engine()
        svc = _svc(store, news)
        record_fact(
            svc,
            "world:harbor:outage",
            occurred_at=t(10),
            now=t(11),
            kind="OUTAGE",
            subject="port:harbor-7",
            scope=["port:harbor-7", "company:AAA"],
        )
        world_v1 = {"world_fact": {"fact_key": "world:harbor:outage", "status": ["OCCURRED"]}}
        plan_id = "plan:harbor-7-outage"
        make_card(
            "scn:harbor:work-order",
            scheduled_at=t(100),
            kind="RUMOR",
            text=W_TEXT,
            symbols=["AAA"],
            world_v1=world_v1,
            delivery_plan={
                "plan_id": plan_id,
                "story_key": "harbor-7-outage",
                "steps": [
                    {
                        "step_id": "work-order-to-repair",
                        "version": "success",
                        "channel": "private",
                        "targets": {
                            "candidates": [
                                {"source": "users", "ids": ["user:maint-1", "user:maint-2"]}
                            ],
                            "quota": 3,
                            "exclude": ["user:dispatcher", "user:insurer"],
                            "fallback": {"candidates": [{"source": "any_user"}]},
                            "seed": "work-order",
                        },
                        "delivery_reason": "INTELLIGENCE:work-order",
                        "delay_seconds": 0,
                        "effective_delay_seconds": 0,
                    },
                    {
                        "step_id": "residents-partial",
                        "source_card_local_id": "scn:harbor:residents",
                        "version": "success",
                        "channel": "private",
                        "targets": {
                            "candidates": [
                                {
                                    "source": "users",
                                    "ids": ["user:alice", "user:bob"],
                                }
                            ],
                            "quota": 2,
                            "seed": "residents",
                        },
                        "delivery_reason": "INTELLIGENCE:residents-partial",
                        "delay_seconds": 60,
                        "effective_delay_seconds": 30,
                        "depends_on": ["work-order-to-repair"],
                    },
                    {
                        "step_id": "public-notice",
                        "source_card_local_id": "scn:harbor:public",
                        "version": "success",
                        "channel": "broadcast",
                        "delay_seconds": 240,
                        "depends_on": ["work-order-to-repair"],
                    },
                ],
            },
        )
        make_card(
            "scn:harbor:residents",
            scheduled_at=t(100),
            kind="RUMOR",
            text=R_TEXT,
            symbols=["AAA"],
            world_v1=world_v1,
        )
        make_card(
            "scn:harbor:public",
            scheduled_at=t(100),
            kind="WORLD_EVENT",
            text=P_TEXT,
            symbols=["AAA"],
            world_v1=world_v1,
        )
        before = activity_snapshot()

        # --- t=100: work order goes to the repair crew first (plus one ordinary
        # player via the life-position reserve); no public notice yet.
        first_tick = tick(engine, t(100))
        assert first_tick["deliveries"]["plans"][0]["plan_id"] == plan_id
        assert first_tick["deliveries"]["plans"][0]["delivered"] == 1
        w_variant = card_texts("scn:harbor:work-order")
        assert w_variant == [W_TEXT]
        r_variant = scenario_success_variant("scn:harbor:residents")
        p_variant = scenario_success_variant("scn:harbor:public")
        assert r_variant and p_variant
        assert broadcasts(p_variant) == []
        assert feed_texts() == []
        assert news_db.list_inbox("user:dispatcher") == []

        timeline = get_plan_timeline(plan_id)
        assert timeline["view"] == "host" and timeline["status"] == "ACTIVE"
        wo = _step(timeline, "work-order-to-repair")
        assert wo["status"] == "DELIVERED"
        assert wo["produced_at"] == t(100).isoformat()
        assert wo["delivered_at"] == t(100).isoformat()
        assert wo["effective_at"] == t(100).isoformat()
        assert wo["published_at"] is None
        assert wo["delivered_count"] == 3 and wo["shortfall"] == 0
        selection = wo["decision"]["selection"]
        assert selection["fallback_used"] == 1
        selected = selection["selected"]
        assert [(s["user_id"], s["source"]) for s in selected[:2]] == [
            ("user:maint-1", "users"),
            ("user:maint-2", "users"),
        ]
        ordinary = selected[2]
        assert ordinary["source"] == "any_user" and ordinary["fallback"] is True
        assert ordinary["reason"] == "LIFE_POSITION"
        assert ordinary["user_id"] in {"user:alice", "user:bob", "user:carol"}
        assert {r["user_id"] for r in wo["receipts"]} == {
            "user:maint-1",
            "user:maint-2",
            ordinary["user_id"],
        }
        # The repair crew actually received the work order.
        assert "user:maint-1" in {r["user_id"] for r in wo["receipts"]}
        assert any(item["variant_id"] for item in news_db.list_inbox("user:maint-1", limit=50))
        # Non-selected players did not receive it.
        others = [u for u in ("user:alice", "user:bob", "user:carol") if u != ordinary["user_id"]]
        for user in others:
            assert all(item["variant_id"] != variant_of("scn:harbor:work-order") for item in news_db.list_inbox(user, limit=50))
        # Residents and public steps wait.
        assert _step(timeline, "residents-partial")["status"] == "PENDING"
        assert _step(timeline, "public-notice")["status"] == "PENDING"
        assert broadcasts(p_variant) == []

        # --- t=160: partial notice reaches the two residents; effective time
        # is delivery + 30s; still not public.
        tick(engine, t(160))
        timeline = get_plan_timeline(plan_id)
        rp = _step(timeline, "residents-partial")
        assert rp["status"] == "DELIVERED"
        assert rp["produced_at"] == t(100).isoformat()
        assert rp["delivered_at"] == t(160).isoformat()
        assert rp["effective_at"] == t(190).isoformat()
        assert rp["published_at"] is None
        assert {r["user_id"] for r in rp["receipts"]} == {"user:alice", "user:bob"}
        assert inbox_variant_ids("user:alice").count(r_variant) == 1
        assert inbox_variant_ids("user:bob").count(r_variant) == 1
        assert r_variant not in inbox_variant_ids("user:carol")
        assert r_variant not in inbox_variant_ids("user:dispatcher")
        assert broadcasts(p_variant) == []
        assert feed_texts() == []

        # --- t=200: repeated advance adds nothing.
        before_t200 = (len(delivery_rows()), len(events("news.delivery.step")))
        tick(engine, t(200))
        assert (len(delivery_rows()), len(events("news.delivery.step"))) == before_t200
        assert _step(get_plan_timeline(plan_id), "public-notice")["status"] == "PENDING"

        # --- t=340: public notice is broadcast by the plan exactly once.
        tick(engine, t(340))
        timeline = get_plan_timeline(plan_id)
        assert timeline["status"] == "COMPLETED"
        public = _step(timeline, "public-notice")
        assert public["status"] == "DELIVERED"
        assert public["produced_at"] == t(100).isoformat()
        assert public["delivered_at"] == t(340).isoformat()
        assert public["effective_at"] == t(340).isoformat()
        assert public["published_at"] == t(340).isoformat()
        assert public["decision"]["delivered_count"] == len(USERS)
        assert public["variant_id"] == p_variant
        assert feed_texts() == [P_TEXT]
        pub_broadcasts = broadcasts(p_variant)
        assert len(pub_broadcasts) == 1
        assert pub_broadcasts[0]["occurred_at"] == t(340).isoformat()
        # The plan-owned referenced WORLD_EVENT card was not also legacy-broadcast.
        assert broadcasts() == pub_broadcasts
        assert inbox_variant_ids("user:dispatcher").count(p_variant) == 1
        # The work order and partial notice never entered the public feed.
        assert W_TEXT not in feed_texts() and R_TEXT not in feed_texts()
        # No world fact, company state, trade or ledger entry was changed by
        # delivery/broadcast.
        assert activity_snapshot() == before
        assert svc.get_fact_state("world:harbor:outage", as_of=t(341), audience="internal") == "UNDISCLOSED"

        # --- Observer visibility at a cutoff (never a full-view leak).
        assert observer_can_read_variant("user:maint-1", variant_of("scn:harbor:work-order"), as_of=t(110)) is True
        assert observer_can_read_variant("user:dispatcher", variant_of("scn:harbor:work-order"), as_of=t(110)) is False
        assert observer_can_read_variant("user:alice", r_variant, as_of=t(110)) is False
        assert observer_can_read_variant("user:alice", r_variant, as_of=t(160)) is True
        assert observer_can_read_variant("user:carol", r_variant, as_of=t(160)) is False
        assert observer_can_read_variant("user:dispatcher", p_variant, as_of=t(330)) is False
        assert observer_can_read_variant("user:dispatcher", p_variant, as_of=t(340)) is True

        dispatcher_early = get_plan_timeline(plan_id, observer="user:dispatcher", as_of=t(160))
        assert dispatcher_early["view"] == "observer" and dispatcher_early["steps"] == []
        dispatcher_late = get_plan_timeline(plan_id, observer="user:dispatcher", as_of=t(340))
        assert [s["step_id"] for s in dispatcher_late["steps"]] == ["public-notice"]
        assert dispatcher_late["steps"][0]["status"] == "PUBLISHED"
        alice_view = get_plan_timeline(plan_id, observer="user:alice", as_of=t(160))
        assert "public-notice" not in {s["step_id"] for s in alice_view["steps"]}
        alice_blob = json.dumps(alice_view, ensure_ascii=False)
        for forbidden in ("maint-1", "maint-2", "fallback", "selection", "shortfall", "decision"):
            assert forbidden not in alice_blob, forbidden
        assert "public-notice" not in {s["step_id"] for s in alice_view["steps"]}
        for step in alice_view["steps"]:
            for receipt in step.get("own_receipts", []):
                assert "user_id" not in receipt
        assert list_observer_receipts("user:dispatcher", as_of=t(340)) == []
        assert {r["variant_id"] for r in list_observer_receipts("user:alice", as_of=t(340))} >= {r_variant}

        # --- Idempotent repeats and restart: no duplicate receipts, broadcast,
        # step events or bot reactions.
        baseline = {
            "deliveries": len(delivery_rows()),
            "broadcasts": len(broadcasts()),
            "receipts": count("SELECT COUNT(*) FROM news_delivery_receipts"),
            "step_events": len(events("news.delivery.step")),
            "plan_events": len(events("news.delivery.plan")),
        }
        tick(engine, t(340))
        tick(engine, t(350))
        assert {
            "deliveries": len(delivery_rows()),
            "broadcasts": len(broadcasts()),
            "receipts": count("SELECT COUNT(*) FROM news_delivery_receipts"),
            "step_events": len(events("news.delivery.step")),
            "plan_events": len(events("news.delivery.plan")),
        } == baseline
        close_connection(room)
        init_schema()
        _store2, _news2, engine2 = make_engine()
        tick(engine2, t(360))
        assert {
            "deliveries": len(delivery_rows()),
            "broadcasts": len(broadcasts()),
            "receipts": count("SELECT COUNT(*) FROM news_delivery_receipts"),
            "step_events": len(events("news.delivery.step")),
            "plan_events": len(events("news.delivery.plan")),
        } == baseline
        assert get_plan_timeline(plan_id)["status"] == "COMPLETED"


def scenario_success_variant(card_id: str) -> str | None:
    from ifrontier.services import scenario_rules

    return scenario_rules.scenario_success_variant_id(card_id)


def variant_of(card_id: str, index: int = 0) -> str:
    rows = get_connection().execute(
        "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL ORDER BY rowid ASC",
        (card_id,),
    ).fetchall()
    return str(rows[index]["variant_id"])


# ---------------------------------------------------------------------------
# 2. Observer relations: relation, company holding, card ownership, promotion
#    and unfilled / reserve reasons
# ---------------------------------------------------------------------------


def test_observer_relations_company_ownership_promotion_and_unfilled(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "observer-sources") as room:
        store, news, _engine = make_engine()
        c1, v1 = emit_material_card(news, text="Clue one")
        c2, v2 = emit_material_card(news, text="Clue two")
        c3, _v3 = emit_material_card(news, text="Owned card")
        c4, v4 = emit_material_card(news, text="Reserve clue")
        # Relation: maint-1 follows dispatcher.
        news.follow(follower_id="user:maint-1", followee_id="user:dispatcher")
        # Company association: alice holds AAA.
        create_account("user:alice", owner_type="user", initial_cash=100.0)
        conn = get_connection()
        with conn:
            conn.execute(
                "INSERT INTO positions(account_id, symbol, quantity) VALUES ('user:alice', 'AAA', 5.0)"
            )
        # Card ownership: carol owns c3.
        news.grant_ownership(card_id=c3, to_user_id="user:carol", granter_id="system", now=t(1))

        plan = register_plan(
            config={
                "plan_id": "plan:observers",
                "story_key": "observers",
                "steps": [
                    {
                        "step_id": "relations",
                        "card_id": c1,
                        "version": "first",
                        "channel": "private",
                        "targets": {
                            "candidates": [
                                {"source": "followers_of", "actor_id": "user:dispatcher"},
                                {"source": "holders_of_symbol", "symbol": "AAA"},
                            ],
                            "quota": 2,
                            "seed": "rel",
                        },
                    },
                    {
                        "step_id": "owners",
                        "card_id": c2,
                        "version": "first",
                        "channel": "private",
                        "targets": {
                            "candidates": [{"source": "card_owners", "card_id": c3}],
                            "quota": 1,
                        },
                    },
                    {
                        "step_id": "promotion",
                        "card_id": c4,
                        "version": "first",
                        "channel": "promotion",
                        "targets": {
                            "candidates": [{"source": "users", "ids": ["user:bob"]}],
                            "quota": 1,
                        },
                        "delivery_reason": "INTELLIGENCE:promotion",
                    },
                    {
                        "step_id": "unfilled",
                        "card_id": c1,
                        "version": "first",
                        "channel": "private",
                        "targets": {
                            "candidates": [{"source": "users", "ids": ["user:ghost"]}],
                            "quota": 2,
                        },
                    },
                    {
                        "step_id": "reserve",
                        "card_id": c3,
                        "version": "first",
                        "channel": "private",
                        "targets": {
                            "candidates": [{"source": "users", "ids": ["user:ghost"]}],
                            "quota": 2,
                            "fallback": {"candidates": [{"source": "any_user"}]},
                            "seed": "reserve",
                        },
                    },
                ],
            },
            t0=t(100),
            now=t(1),
        )
        assert plan["idempotent"] is False

        advance_deliveries(now=t(100), plan_ids=["plan:observers"])
        timeline = get_plan_timeline("plan:observers")
        relations = _step(timeline, "relations")
        assert relations["status"] == "DELIVERED"
        assert [(r["user_id"], r["selection_source"]) for r in relations["receipts"]] == [
            ("user:maint-1", "followers_of"),
            ("user:alice", "holders_of_symbol"),
        ]
        owners = _step(timeline, "owners")
        assert [(r["user_id"], r["selection_source"]) for r in owners["receipts"]] == [
            ("user:carol", "card_owners")
        ]
        promotion = _step(timeline, "promotion")
        assert promotion["status"] == "DELIVERED"
        assert promotion["published_at"] is None
        assert promotion["decision"]["recipients"][0]["user_id"] == "user:bob"
        assert promotion["decision"]["delivery_reason"] == "INTELLIGENCE:promotion"
        # Paid/social promotion reaches the inbox but not the public feed.
        assert v4 in inbox_variant_ids("user:bob")
        assert "Reserve clue" not in feed_texts()
        # No qualified observer and no reserve -> unfilled with a reason.
        unfilled = _step(timeline, "unfilled")
        assert unfilled["status"] == "UNFILLED"
        assert unfilled["shortfall"] == 2
        assert unfilled["reason"] == "NO_QUALIFIED_OBSERVER"
        assert unfilled["receipts"] == []
        assert unfilled["decision"]["selection"]["shortfall_reason"] == "NO_QUALIFIED_OBSERVER"
        # Reserve fills the quota from ordinary players.
        reserve = _step(timeline, "reserve")
        assert reserve["status"] == "DELIVERED"
        assert reserve["decision"]["selection"]["fallback_used"] == 2
        assert reserve["shortfall"] == 0
        assert all(r["selection_source"] == "any_user" for r in reserve["receipts"])
        assert timeline["status"] == "PARTIAL"
        assert len(events("news.delivery.step")) == 5

        # Exact delivery rows: relations 2 + owners 1 + promotion 1 + reserve 2.
        assert len(delivery_rows()) == 6
        # Replay is a no-op; same plan config replays; different semantics conflict.
        before = (len(delivery_rows()), len(events("news.delivery.step")), len(events("news.delivery.reacted")))
        advance_deliveries(now=t(100), plan_ids=["plan:observers"])
        assert (len(delivery_rows()), len(events("news.delivery.step")), len(events("news.delivery.reacted"))) == before
        small = {
            "plan_id": "plan:replay",
            "story_key": "replay",
            "steps": [
                {
                    "step_id": "s",
                    "card_id": c1,
                    "version": "first",
                    "channel": "private",
                    "targets": {"candidates": [{"source": "users", "ids": ["user:carol"]}], "quota": 1},
                }
            ],
        }
        first = register_plan(config=small, t0=t(100), now=t(3))
        second = register_plan(config=small, t0=t(100), now=t(4))
        assert first["idempotent"] is False and second["idempotent"] is True
        assert count("SELECT COUNT(*) FROM news_delivery_plans WHERE plan_id = 'plan:replay'") == 1
        with pytest.raises(NewsDeliveryConflictError):
            register_plan(
                config={**small, "steps": [{**small["steps"][0], "channel": "broadcast"}]},
                t0=t(100),
                now=t(5),
            )
        with pytest.raises(NewsDeliveryValidationError):
            register_plan(
                config={
                    "plan_id": "plan:bad",
                    "steps": [
                        {"step_id": "a", "card_id": "missing-card", "channel": "private", "targets": {"candidates": [{"source": "any_user"}], "quota": 1}}
                    ],
                },
                t0=t(100),
                now=t(6),
            )
        with pytest.raises(NewsDeliveryValidationError):
            register_plan(
                config={
                    "plan_id": "plan:bad2",
                    "steps": [
                        {
                            "step_id": "a",
                            "card_id": c1,
                            "channel": "private",
                            "targets": {"candidates": [{"source": "any_user"}], "quota": 1},
                            "depends_on": ["b"],
                        },
                        {
                            "step_id": "b",
                            "card_id": c1,
                            "channel": "private",
                            "targets": {"candidates": [{"source": "any_user"}], "quota": 1},
                            "depends_on": ["a"],
                        },
                    ],
                },
                t0=t(100),
                now=t(7),
            )


# ---------------------------------------------------------------------------
# 3. Precursor, suppression, abort and effective delay
# ---------------------------------------------------------------------------


def test_precursor_suppression_abort_and_delay(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "precursor-abort") as room:
        store, news, _engine = make_engine()
        c1, v1 = emit_material_card(news, text="Precursor complete")
        c2, v2 = emit_material_card(news, text="Second clue")
        c3, v3 = emit_material_card(news, text="After suppressed")
        c4, v4 = emit_material_card(news, text="Aborted clue")
        c5, v5 = emit_material_card(news, text="Plan aborted clue")
        register_plan(
            config={
                "plan_id": "plan:precursor",
                "story_key": "precursor",
                "steps": [
                    {
                        "step_id": "precursor",
                        "card_id": c1,
                        "version": "first",
                        "channel": "private",
                        "targets": {"candidates": [{"source": "users", "ids": ["user:alice"]}], "quota": 1},
                        "delay_seconds": 0,
                        "effective_delay_seconds": 30,
                    },
                    {
                        "step_id": "suppressed",
                        "card_id": c2,
                        "version": "first",
                        "channel": "private",
                        "targets": {"candidates": [{"source": "users", "ids": ["user:bob"]}], "quota": 1},
                        "delay_seconds": 60,
                        "suppress_if": [{"type": "fact_occurred", "fact_key": "world:story:kill"}],
                    },
                    {
                        "step_id": "after-suppressed",
                        "card_id": c3,
                        "version": "first",
                        "channel": "private",
                        "targets": {"candidates": [{"source": "users", "ids": ["user:carol"]}], "quota": 1},
                        "depends_on": ["suppressed"],
                    },
                    {
                        "step_id": "aborted-by-step",
                        "card_id": c4,
                        "version": "first",
                        "channel": "private",
                        "targets": {"candidates": [{"source": "users", "ids": ["user:dispatcher"]}], "quota": 1},
                        "delay_seconds": 120,
                        "abort_if": [{"type": "fact_occurred", "fact_key": "world:story:kill"}],
                    },
                ],
            },
            t0=t(100),
            now=t(1),
        )
        register_plan(
            config={
                "plan_id": "plan:abort",
                "story_key": "abort",
                "abort_if": [{"type": "company_state", "symbol": "AAA", "states": ["EXITED"]}],
                "steps": [
                    {
                        "step_id": "a",
                        "card_id": c5,
                        "version": "first",
                        "channel": "private",
                        "targets": {"candidates": [{"source": "users", "ids": ["user:alice"]}], "quota": 1},
                    }
                ],
            },
            t0=t(200),
            now=t(1),
        )

        # t=100: only the precursor step fires; effective_at is +30s.
        advance_deliveries(now=t(100))
        timeline = get_plan_timeline("plan:precursor")
        precursor = _step(timeline, "precursor")
        assert precursor["status"] == "DELIVERED"
        assert precursor["delivered_at"] == t(100).isoformat()
        assert precursor["effective_at"] == t(130).isoformat()
        assert v1 in inbox_variant_ids("user:alice")
        assert v2 not in inbox_variant_ids("user:bob")
        assert list_observer_receipts("user:alice", as_of=t(100))[0]["effective_at"] == t(130).isoformat()
        assert list_observer_receipts("user:alice", as_of=t(100))[0]["effective_at"] >= t(100).isoformat()

        # t=120: suppression fact occurs.  t=160: suppressed step is due ->
        # SUPPRESSED; dependent step SKIPPED; step-level abort fires early.
        record_fact(
            _svc(store, news), "world:story:kill", occurred_at=t(120), now=t(121)
        )
        advance_deliveries(now=t(160))
        timeline = get_plan_timeline("plan:precursor")
        suppressed = _step(timeline, "suppressed")
        assert suppressed["status"] == "SUPPRESSED"
        assert suppressed["reason"] == "SUPPRESSED_BY_CONDITION"
        assert suppressed["receipts"] == []
        assert suppressed["decision"]["matched"][0]["fact_key"] == "world:story:kill"
        assert v2 not in inbox_variant_ids("user:bob")
        skipped = _step(timeline, "after-suppressed")
        assert skipped["status"] == "SKIPPED"
        assert skipped["reason"] == "DEPENDENCY_SUPPRESSED"
        assert v3 not in inbox_variant_ids("user:carol")
        aborted = _step(timeline, "aborted-by-step")
        assert aborted["status"] == "ABORTED"
        assert aborted["reason"] == "STEP_ABORTED_BY_CONDITION"
        assert v4 not in inbox_variant_ids("user:dispatcher")
        # The pending plan was aborted by the exited company before its t0 step.
        exit_company("AAA", at=t(150))
        advance_deliveries(now=t(170))
        abort_timeline = get_plan_timeline("plan:abort")
        assert abort_timeline["status"] == "ABORTED"
        assert _step(abort_timeline, "a")["status"] == "ABORTED"
        assert _step(abort_timeline, "a")["reason"] == "PLAN_ABORTED_BY_CONDITION"
        assert v5 not in inbox_variant_ids("user:alice")
        assert v5 not in inbox_variant_ids("user:carol")
        assert any(e.get("payload", {}).get("status") == "ABORTED" for e in events("news.delivery.step"))


# ---------------------------------------------------------------------------
# 4. One reaction per delivery / broadcast, retry and restart idempotency
# ---------------------------------------------------------------------------


def test_reaction_and_broadcast_are_idempotent_across_retries_and_restart(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "reaction-idempotent") as room:
        store, news, _engine = make_engine()
        c1, v1 = emit_material_card(news, text="Private tip to a bot")
        c2, v2 = emit_material_card(news, text="Public broadcast clue")
        register_plan(
            config={
                "plan_id": "plan:reactions",
                "story_key": "reactions",
                "steps": [
                    {
                        "step_id": "to-bot",
                        "card_id": c1,
                        "version": "first",
                        "channel": "private",
                        "targets": {"candidates": [{"source": "users", "ids": ["bot:ret:1"]}], "quota": 1},
                        "delivery_reason": "INTELLIGENCE:bot-tip",
                    },
                    {
                        "step_id": "public",
                        "card_id": c2,
                        "version": "first",
                        "channel": "broadcast",
                    },
                ],
            },
            t0=t(100),
            now=t(1),
        )
        calls: list[dict] = []

        def recorder(**kwargs):
            calls.append(kwargs)
            return []

        advance_deliveries(now=t(100), plan_ids=["plan:reactions"], reactor=recorder)
        assert [("delivery_event" in c, "broadcast_event" in c) for c in calls] == [
            (True, False),
            (False, True),
        ]
        assert calls[0]["delivery_event"].payload["to_player_id"] == "bot:ret:1"
        assert calls[0]["delivery_event"].payload["variant_id"] == v1
        assert calls[1]["broadcast_event"].payload["variant_id"] == v2
        timeline = get_plan_timeline("plan:reactions")
        assert [_step(timeline, s)["status"] for s in ("to-bot", "public")] == [
            "DELIVERED",
            "DELIVERED",
        ]
        assert len(events("news.delivery.reacted")) == 2
        delivered_events = events("news.delivered") + events("EventType.NEWS_DELIVERED")
        assert len(delivered_events) == 1 + len(USERS)
        assert len(broadcasts(v2)) == 1

        # Same tick / later tick / direct duplicate request: no new reaction,
        # delivery or broadcast.
        baseline = {
            "deliveries": len(delivery_rows()),
            "broadcasts": len(broadcasts()),
            "receipts": count("SELECT COUNT(*) FROM news_delivery_receipts"),
            "reactions": len(events("news.delivery.reacted")),
        }
        advance_deliveries(now=t(100), plan_ids=["plan:reactions"], reactor=recorder)
        advance_deliveries(now=t(110), plan_ids=["plan:reactions"], reactor=recorder)
        assert {
            "deliveries": len(delivery_rows()),
            "broadcasts": len(broadcasts()),
            "receipts": count("SELECT COUNT(*) FROM news_delivery_receipts"),
            "reactions": len(events("news.delivery.reacted")),
        } == baseline

        assert len(calls) == 2

        # A bot decision that already exists under the delivery correlation
        # prevents a second reaction after a crash-like retry.
        register_plan(
            config={
                "plan_id": "plan:existing-reaction",
                "story_key": "existing-reaction",
                "steps": [
                    {
                        "step_id": "s",
                        "card_id": c1,
                        "version": "first",
                        "channel": "private",
                        "targets": {"candidates": [{"source": "users", "ids": ["bot:ret:1"]}], "quota": 1},
                        "delivery_reason": "INTELLIGENCE:already-reacted",
                    }
                ],
            },
            t0=t(120),
            now=t(2),
        )
        from ifrontier.domain.events.envelope import EventEnvelopeJson
        from ifrontier.domain.events.types import EventType
        from uuid import uuid4

        # Pre-seed a bot decision under this plan's deterministic delivery
        # correlation (the same id the boundary will use for its delivery).
        real_corr = news_delivery.delivery_correlation_id(
            "plan:existing-reaction", "s", v1, "bot:ret:1"
        )
        pre = EventEnvelopeJson(
            event_id=uuid4(),
            event_type=str(EventType.AI_COMMONBOT_DECISION),
            occurred_at=t(120),
            correlation_id=real_corr,
            actor={"agent_id": "bot:ret:1"},
            payload={"bot_id": "bot:ret:1", "symbol": "AAA", "action": "HOLD"},
        )
        store.append(pre)
        # An existing reaction under the correlation means no duplicate reactor
        # call; the boundary records a marker with the reason instead.
        calls2: list[dict] = []
        advance_deliveries(now=t(120), plan_ids=["plan:existing-reaction"], reactor=lambda **kw: calls2.append(kw) or [])
        assert calls2 == []
        markers = [
            e for e in events("news.delivery.reacted")
            if e["payload"].get("plan_id") == "plan:existing-reaction"
        ]
        assert len(markers) == 1
        assert markers[0]["payload"]["reason"] == "EXISTING_CORRELATION_REACTION"
        assert _step(get_plan_timeline("plan:existing-reaction"), "s")["status"] == "DELIVERED"

        # Restart: same receipts/events; a fresh reactor is not called again.
        baseline = {
            "deliveries": len(delivery_rows()),
            "broadcasts": len(broadcasts()),
            "receipts": count("SELECT COUNT(*) FROM news_delivery_receipts"),
            "reactions": len(events("news.delivery.reacted")),
        }
        close_connection(room)
        init_schema()
        _store2, _news2, _engine2 = make_engine()
        calls3: list[dict] = []
        advance_deliveries(now=t(130), reactor=lambda **kw: calls3.append(kw) or [])
        assert calls3 == []
        assert {
            "deliveries": len(delivery_rows()),
            "broadcasts": len(broadcasts()),
            "receipts": count("SELECT COUNT(*) FROM news_delivery_receipts"),
            "reactions": len(events("news.delivery.reacted")),
        } == baseline

# ---------------------------------------------------------------------------
# 5. Plan-owned failure alternative (legacy failure broadcast is not duplicated)
# ---------------------------------------------------------------------------


def test_plan_owned_failure_alternative_is_delivered_by_failure_step(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "failure-plan") as room:
        store, news, engine = make_engine()
        alt_text = "Alternative report: the auction was cancelled by the port authority."
        make_card(
            "scn:auction",
            scheduled_at=t(100),
            kind="WORLD_EVENT",
            text="The auction opened.",
            symbols=["AAA"],
            world_v1={"min_cash": {"account_id": "no-such-account", "amount": 1000}},
            failure_outcome={"text": alt_text},
            delivery_plan={
                "plan_id": "plan:auction-failure",
                "story_key": "auction",
                "steps": [
                    {
                        "step_id": "failure-report",
                        "version": "failure",
                        "channel": "broadcast",
                        "delay_seconds": 0,
                    },
                    {
                        "step_id": "success-report-unused",
                        "version": "success",
                        "channel": "broadcast",
                        "delay_seconds": 0,
                    },
                ],
            },
        )
        tick(engine, t(100))
        assert news_db.get_scenario_state("scn:auction")["scenario_outcome"] == "FAILURE"
        variant_rows = variant_texts("scn:auction")
        assert [v["text"] for v in variant_rows] == [alt_text]
        alt_variant = variant_rows[0]["variant_id"]
        # The plan's failure step broadcast the alternative once; the legacy
        # failure broadcast was suppressed because the plan owns this card.
        assert [b["occurred_at"] for b in broadcasts(alt_variant)] == [t(100).isoformat()]
        assert len(broadcasts()) == 1
        assert feed_texts() == [alt_text]
        timeline = get_plan_timeline("plan:auction-failure")
        failure_step = _step(timeline, "failure-report")
        assert failure_step["status"] == "DELIVERED"
        assert failure_step["published_at"] == t(100).isoformat()
        unused = _step(timeline, "success-report-unused")
        assert unused["status"] == "SKIPPED"
        assert unused["reason"] == "TARGET_CARD_DID_NOT_SUCCEED"
        assert timeline["status"] == "PARTIAL"
        # Repeating the tick does not re-broadcast or re-send.
        baseline = (len(delivery_rows()), len(broadcasts()), len(events("news.delivery.step")))
        tick(engine, t(110))
        assert (len(delivery_rows()), len(broadcasts()), len(events("news.delivery.step"))) == baseline
        assert feed_texts() == [alt_text]


# ---------------------------------------------------------------------------
# 6. A referenced earlier root card is broadcast by the plan before a later
#    branch that requires that broadcast and its 30s window
# ---------------------------------------------------------------------------


def test_plan_broadcast_of_referenced_root_precedes_dependent_branch(tmp_path, monkeypatch):
    with isolated_room(tmp_path, monkeypatch, "root-notice") as room:
        store, news, engine = make_engine()
        root_text = "ROOT: dock workers threaten a strike next week."
        good_text = "GOOD: the operator and union reached a temporary agreement."
        make_card(
            "scn:root",
            scheduled_at=t(30),
            kind="MAJOR_EVENT",
            text=root_text,
            symbols=["AAA", "BBB"],
            tags=["scenario", "strike"],
        )
        make_card(
            "scn:good",
            scheduled_at=t(90),
            kind="RUMOR",
            text=good_text,
            symbols=["AAA"],
            parent_card_id="scn:root",
            world_v1={
                "requires_broadcast_card": "scn:root",
                "min_window_seconds": 30,
            },
            delivery_plan={
                "plan_id": "plan:root-notice",
                "story_key": "strike",
                "steps": [
                    {
                        "step_id": "notice",
                        "version": "success",
                        "channel": "broadcast",
                        "source_card_local_id": "scn:root",
                        "delay_seconds": 30,
                    }
                ],
            },
        )
        # t=30: root emits, but its legacy broadcast is owned by the plan and
        # the notice step is due 30s after the root's schedule (t=60).
        tick(engine, t(30))
        root_variant = card_texts("scn:root") and variant_of("scn:root")
        assert root_variant
        assert card_texts("scn:root") == [root_text]
        assert broadcasts(root_variant) == []
        assert feed_texts() == []
        timeline = get_plan_timeline("plan:root-notice")
        assert _step(timeline, "notice")["status"] == "PENDING"

        # t=60: the plan broadcasts the root notice (legacy broadcast skipped).
        tick(engine, t(60))
        assert [b["occurred_at"] for b in broadcasts(root_variant)] == [t(60).isoformat()]
        assert len(broadcasts()) == 1
        assert feed_texts() == [root_text]

        # t=90: the dependent branch sees the real root broadcast + 30s window.
        tick(engine, t(90))
        assert card_texts("scn:good") == [good_text]
        assert news_db.get_scenario_state("scn:good")["scenario_outcome"] == "SUCCESS"
        assert "GOOD:" not in " ".join(feed_texts())
        assert _step(get_plan_timeline("plan:root-notice"), "notice")["status"] == "DELIVERED"
