"""P1 world-war intelligence card: real, configurable world effects.

The world-war intervention card must change world history instead of writing a
fake ``{status: EXECUTED, simulated: true}`` receipt.  These tests use the real
market/inventory/plot/world-fact/publication stack:

* two purchased world-war authorizations: consuming the first records a real
  OCCURRED fact + plot instance + approved news and lets the authored scenario
  card publish; the second creates an independent occurrence that observes the
  first through ``aftermath_of`` and fact premises;
* one destroyed and one consumed authorization: a destroyed card writes no
  history and never blocks the other authorization;
* duplicate consume 409 / same-key replay; identical configs auto-number
  without any global "already happened" lock;
* unconfigured/unknown/invalid actions fail explicitly with no fake receipt,
  no credential consumption and no world writes;
* player-supplied action/fact/plot fields in purchase/consume bodies are
  refused; copied text and forged receipts cannot consume;
* a failed (or simulated) effect rolls back credential consumption and facts,
  and the same request key succeeds after the transient failure;
* the explicit non-formal simulated fallback is only reachable by a direct
  caller passing ``allow_simulated=True`` -- never by the HTTP route;
* ``RoomEngine`` wires the real hook used by the market inventory service.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from news_market_test_support import MarketEnv, market_env, news_db  # noqa: F401
from world_plot_delivery_support import (
    card_texts,
    feed_texts,
    make_card,
    make_engine,
    plot_events,
    tick,
)
from ifrontier.app import room_engine
from ifrontier.app.room_engine import RoomEngine
from ifrontier.infra.sqlite import db, news_market as market_db
from ifrontier.infra.sqlite import world_plot_instances as inst_db
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services import world_intervention, world_plot, world_publication
from ifrontier.services.news_market import MarketError

BASE = datetime.fromisoformat("2026-12-18T00:00:00+00:00")

WAR_RIGHTS = {
    "hold": True,
    "resale": True,
    "cite": True,
    "verify": True,
    "disclose": True,
    "intervene": True,
    "intervention_kind": "WORLD_WAR_LAUNCH",
}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _count(sql: str, params: tuple = ()) -> int:
    row = db.get_connection().execute(sql, params).fetchone()
    return int(row[0]) if row is not None else 0


def _fact_rows(fact_key: str) -> list[dict]:
    rows = db.get_connection().execute(
        "SELECT * FROM world_fact_records WHERE fact_key = ? ORDER BY version ASC",
        (fact_key,),
    ).fetchall()
    return [dict(row) for row in rows]


def _publication_rows(fact_key: str) -> list[dict]:
    rows = db.get_connection().execute(
        "SELECT * FROM world_fact_publications WHERE fact_key = ? ORDER BY rowid ASC",
        (fact_key,),
    ).fetchall()
    return [dict(row) for row in rows]


def _action_events() -> list[dict]:
    rows = db.get_connection().execute(
        "SELECT event_id, event_type, occurred_at, payload_json FROM events "
        "WHERE event_type = ? ORDER BY rowid ASC",
        (world_intervention.WORLD_ACTION_EVENT,),
    ).fetchall()
    return [dict(row) for row in rows]


def _credential_status(credential_id: str) -> str:
    row = db.get_connection().execute(
        "SELECT status FROM rights WHERE credential_id = ?", (credential_id,)
    ).fetchone()
    assert row is not None
    return str(row["status"])


def _instance_status(instance_id: str) -> str:
    row = market_db.get_instance(instance_id)
    assert row is not None
    return str(row["status"])


def _war_action(**overrides):
    action = {
        "version": 1,
        "kind": "WORLD_WAR_LAUNCH",
        "template_key": "world-war",
        "participants": ["polity:north", "polity:south"],
        "fact_prefix": "world:war",
        "subject": "world:war",
        "scope": ["world:war", "company:AAA"],
        "attributes": {"severity": "global"},
        "publication": {
            "summary": "World war has begun.",
            "kind": "WORLD_EVENT",
            "symbols": ["AAA"],
            "tags": ["world_war", "scenario"],
            "public_attributes": {"severity": "global"},
        },
    }
    action.update(overrides)
    return action


def _war_item(description: str, action: dict, *, price: float = 3000.0) -> dict:
    """One server-authored room store item (trusted snapshot/config shape)."""
    return {
        "kind": "WORLD_EVENT",
        "price_cash": price,
        "description": description,
        "requires_symbols": False,
        "trigger_mode": "IMMEDIATE",
        "tags": ["war"],
        "rarity": "RARE",
        "enabled": True,
        "chain_defaults": {
            "rights": dict(WAR_RIGHTS),
            "intervention_kind": "WORLD_WAR_LAUNCH",
            "world_action": action,
        },
    }


def _purchase(env: MarketEnv, offer_id: str, *, actor: str = "alice") -> dict:
    resp = env.post(
        "/news/market/purchase",
        actor=actor,
        key=f"buy-{uuid4()}",
        body={"offer_id": offer_id},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _consume(env: MarketEnv, instance_id: str, *, actor: str = "alice", key: str | None = None, body: dict | None = None):
    return env.post(
        f"/news/inventory/{instance_id}/consume",
        actor=actor,
        key=key or f"consume-{uuid4()}",
        body=body if body is not None else {},
    )


def _create_offer(env: MarketEnv, description: str, action: dict | None, *, price: float = 1200.0, rights: dict | None = None) -> dict:
    kwargs = dict(
        kind="WORLD_EVENT",
        price_cash=price,
        delivery_mode="IMMEDIATE",
        text_template=description,
        description=description,
        tags=["war"],
        rights=dict(WAR_RIGHTS if rights is None else rights),
        stock_total=1,
    )
    if action is not None:
        kwargs["world_action"] = action
    return env.create_offer(**kwargs)


def _scenario_setup(env: MarketEnv) -> tuple[dict, dict]:
    """Author two war news cards and two trusted store items; return offers."""
    make_card(
        "scn:war:1",
        scheduled_at=BASE,
        kind="WORLD_EVENT",
        text="North and South declare war (first occurrence).",
        symbols=["AAA"],
        tags=["scenario", "world_war"],
        world_v1={"world_fact": {"fact_key": "world:war:1:began", "status": ["OCCURRED"]}},
    )
    make_card(
        "scn:war:2",
        scheduled_at=BASE,
        kind="WORLD_EVENT",
        text="East and West declare a second war.",
        symbols=["AAA"],
        tags=["scenario", "world_war"],
        world_v1={
            "world_fact": [
                {"fact_key": "world:war:1:began", "status": ["OCCURRED"]},
                {"fact_key": "world:war:2:began", "status": ["OCCURRED"]},
            ]
        },
    )
    action1 = _war_action(
        card_id="scn:war:1",
        candidate_id="plot:war:1",
        premises=[{"type": "fact_occurred", "fact_key": "world:war:1:began"}],
        participants=["polity:north", "polity:south"],
    )
    action2 = _war_action(
        card_id="scn:war:2",
        candidate_id="plot:war:2",
        occurred_fact_key="world:war:2:began",
        aftermath_fact_key="world:war:2:armistice",
        participants=["polity:east", "polity:west"],
        premises=[
            {"type": "fact_occurred", "fact_key": "world:war:1:began"},
            {"type": "fact_occurred", "fact_key": "world:war:2:began"},
        ],
    )
    env.set_room_store_items(
        [
            _war_item("war authorization alpha", action1, price=3000.0),
            _war_item("war authorization beta", action2, price=3200.0),
        ]
    )
    resp = env.get("/news/market/catalog", actor="alice")
    assert resp.status_code == 200, resp.text
    by_desc = {item["description"]: item for item in resp.json()["items"]}
    assert set(by_desc) == {"war authorization alpha", "war authorization beta"}
    for item in by_desc.values():
        assert item["rights"]["intervene"] is True
        assert item["rights"]["intervention_kind"] == "WORLD_WAR_LAUNCH"
        assert item["effects"]["intervention"]["kind"] == "WORLD_WAR_LAUNCH"
        # Trusted configuration is never exposed on the public quote view.
        assert "world_action" not in item
    # The trusted config is carried from the scenario store item into the
    # server-persisted offer content.
    offer_row = market_db.get_offer(by_desc["war authorization alpha"]["offer_id"])
    assert offer_row is not None
    content = json.loads(offer_row["content_json"])
    assert content["chain_defaults"]["world_action"]["template_key"] == "world-war"
    assert content["chain_defaults"]["world_action"]["card_id"] == "scn:war:1"
    return by_desc["war authorization alpha"], by_desc["war authorization beta"]


def test_frozen_world_package_snapshot_preserves_trusted_world_action() -> None:
    """A scenario/template store item keeps its trusted world_action in the
    materialized room snapshot; the room store parser keeps chain_defaults."""
    from ifrontier.app.room_meta import RoomNewsStoreItemConfig
    from ifrontier.services import world_template_common, world_template_package

    action = _war_action(
        card_id="scn:war:1",
        candidate_id="plot:war:1",
        premises=[{"type": "fact_occurred", "fact_key": "world:war:1:began"}],
    )
    package = {
        "format": "ifrontier.world_package",
        "format_version": 2,
        "background_story": "A world-war snapshot package.",
        "worldview": {"featured_symbols": ["AAA"]},
        "news_store_items": [_war_item("packaged war authorization", action, price=2900.0)],
        "cards": [],
    }
    normalized = world_template_package.normalize_world_package(package)
    materialized = world_template_common.materialize_world_package(
        normalized,
        scope_id="room:snapshot-test",
        time_base={"source": "test", "epoch": _iso(BASE)},
        resolve_time=True,
    )
    stored = materialized["store_items"][0]
    assert stored["chain_defaults"]["world_action"] == action
    assert stored["chain_defaults"]["rights"]["intervene"] is True
    assert stored["chain_defaults"]["rights"]["intervention_kind"] == "WORLD_WAR_LAUNCH"
    parsed = RoomNewsStoreItemConfig(**stored)
    assert parsed.chain_defaults["world_action"]["template_key"] == "world-war"
    assert parsed.chain_defaults["world_action"]["card_id"] == "scn:war:1"
    assert parsed.chain_defaults["rights"]["intervention_kind"] == "WORLD_WAR_LAUNCH"


# ---------------------------------------------------------------------------
# 1. Two configured wars: real history, independent occurrences, aftermath
# ---------------------------------------------------------------------------


def test_two_world_war_authorizations_create_real_history_and_second_sees_first(
    market_env: MarketEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = market_env
    offer1, offer2 = _scenario_setup(env)
    war1 = _purchase(env, offer1["offer_id"])
    war2 = _purchase(env, offer2["offer_id"])
    assert war1["instance_id"] != war2["instance_id"]
    assert war1["credential_id"] != war2["credential_id"]
    assert _credential_status(war1["credential_id"]) == "ACTIVE"
    assert _credential_status(war2["credential_id"]) == "ACTIVE"
    assert env.cash("alice") == pytest.approx(100_000.0 - 3000.0 - 3200.0)

    news_before = _count("SELECT COUNT(*) FROM news")
    variants_before = _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL")
    events_before = _count("SELECT COUNT(*) FROM events")
    broadcasts_before = _count(
        "SELECT COUNT(*) FROM events WHERE event_type IN ('news.broadcasted','EventType.NEWS_BROADCASTED')"
    )

    # The second war requires the first war's fact in its premises: consuming
    # it first must fail explicitly and roll back without consuming anything.
    early = _consume(env, war2["instance_id"], key=f"early-war2-{uuid4()}")
    assert early.status_code == 409, early.text
    assert "WORLD_ACTION_PREMISE_FAILED" in early.json()["detail"]
    assert _credential_status(war2["credential_id"]) == "ACTIVE"
    assert _instance_status(war2["instance_id"]) == "ACTIVE"
    assert _count("SELECT COUNT(*) FROM world_fact_records") == 0
    assert _count("SELECT COUNT(*) FROM world_plot_instances") == 0
    assert _count("SELECT COUNT(*) FROM world_plot_candidates") == 0
    assert _count("SELECT COUNT(*) FROM world_fact_publications") == 0
    assert _action_events() == []
    assert _count("SELECT COUNT(*) FROM news") == news_before
    assert _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == variants_before
    assert _count("SELECT COUNT(*) FROM events") == events_before
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 0
    assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'CONSUME'") == 0
    state2 = news_db.get_scenario_state("scn:war:2")
    assert state2 is None or (
        not state2["scenario_outcome"] and not state2["is_suppressed"]
    )

    # --- Consume the first authorization ---------------------------------
    key1 = f"consume-war1-{uuid4()}"
    resp1 = _consume(env, war1["instance_id"], key=key1)
    assert resp1.status_code == 200, resp1.text
    body1 = resp1.json()
    assert body1["status"] == "CONSUMED"
    assert body1["action"] == "WORLD_WAR_LAUNCH"
    assert body1["credential_id"] == war1["credential_id"]
    assert body1["resale_allowed"] is False
    effect1 = body1["world_effect"]
    assert effect1["action"] == "WORLD_WAR_LAUNCH"
    assert effect1["status"] == "EXECUTED"
    assert effect1["simulated"] is False
    assert effect1["executed"] is True
    assert effect1["effect_ref"] == f"world:WORLD_WAR_LAUNCH:{war1['instance_id']}"
    assert effect1["occurred_fact_key"] == "world:war:1:began"
    assert effect1["occurred_fact_version"] == 1
    assert effect1["aftermath_fact_key"] == "world:war:1:armistice"
    assert effect1["plot_instance_id"] == "world-war#1"
    assert effect1["plot_instance_sequence"] == 1
    assert effect1["aftermath_of"] is None
    assert effect1["candidate_id"] == "plot:war:1"
    assert effect1["candidate_outcome"] == "READY"
    assert effect1["scenario_card_id"] == "scn:war:1"
    assert effect1["publication"]["status"] in {"PUBLISHED", "ALREADY_PUBLISHED"}
    assert effect1["publication"]["card_id"]
    assert effect1["publication"]["variant_id"]
    assert effect1["event_id"]
    assert effect1["world_event_id"] == effect1["event_id"]
    assert effect1["market_instance_id"] == war1["instance_id"]
    assert effect1["offer_id"] == war1["offer_id"]
    assert effect1["credential_id"] == war1["credential_id"]
    assert effect1["source"] == "offer_world_action"
    assert _credential_status(war1["credential_id"]) == "USED"
    assert _credential_status(war2["credential_id"]) == "ACTIVE"

    # The fact is a real OCCURRED record at the authoritative server time with
    # source / offer / credential / attribution metadata.
    facts1 = _fact_rows("world:war:1:began")
    assert len(facts1) == 1
    fact1 = facts1[0]
    assert fact1["status"] == "OCCURRED"
    assert fact1["occurred_at"] == _iso(BASE)
    assert fact1["recorded_at"] == _iso(BASE)
    assert fact1["source_type"] == "HOST_EVENT"
    assert fact1["source_ref"] == f"world_action:{war1['instance_id']}:WORLD_WAR_LAUNCH:world:war:1:began"
    attrs1 = json.loads(fact1["attributes_json"])
    assert attrs1["market_instance_id"] == war1["instance_id"]
    assert attrs1["market_card_id"] == war1["card_id"]
    assert attrs1["market_offer_id"] == war1["offer_id"]
    assert attrs1["offer_content_hash"]
    assert attrs1["actor_id"] == env.actors["alice"]
    assert attrs1["credential_id"] == war1["credential_id"]
    assert attrs1["action"] == "WORLD_WAR_LAUNCH"
    assert attrs1["intervention_kind"] == "WORLD_WAR_LAUNCH"
    assert attrs1["plot_instance_id"] == "world-war#1"
    assert attrs1["scenario_card_id"] == "scn:war:1"
    assert attrs1["participants"] == ["polity:north", "polity:south"]
    assert attrs1["severity"] == "global"
    evidence1 = json.loads(fact1["evidence_json"])
    assert evidence1["offer_id"] == war1["offer_id"]
    assert evidence1["market_instance_id"] == war1["instance_id"]
    assert evidence1["credential_id"] == war1["credential_id"]
    assert evidence1["plot_instance_id"] == "world-war#1"
    assert evidence1["action"] == "WORLD_WAR_LAUNCH"

    # Real plot instance + candidate + deterministic plot-outcome event.
    instance1 = inst_db.get_instance("world-war#1")
    assert instance1 is not None
    assert instance1["template_key"] == "world-war"
    assert instance1["sequence"] == 1
    assert instance1["participants"] == ["polity:north", "polity:south"]
    assert instance1["aftermath_of"] is None
    assert instance1["occurred_fact_key"] == "world:war:1:began"
    assert instance1["aftermath_fact_key"] == "world:war:1:armistice"
    assert instance1["card_id"] == "scn:war:1"
    assert instance1["candidate_id"] == "plot:war:1"
    assert instance1["status"] == "ACTIVE"  # candidate READY mirror
    from ifrontier.infra.sqlite import world_facts as wf_db

    cand1 = wf_db.get_plot_candidate("plot:war:1")
    assert cand1 is not None and cand1["outcome"] == "READY"
    assert [e["outcome"] for e in plot_events("plot:war:1")] == ["READY"]
    assert plot_events("plot:war:1")[-1]["instance_id"] == "world-war#1"

    # Approved world publication -> real news card/variant + broadcast.
    pubs1 = _publication_rows("world:war:1:began")
    assert len(pubs1) == 1
    assert pubs1[0]["relation"] == "REPORTS"
    assert pubs1[0]["news_card_id"] == effect1["publication"]["card_id"]
    assert pubs1[0]["news_variant_id"] == effect1["publication"]["variant_id"]
    assert news_db.get_main_card(effect1["publication"]["card_id"]) is not None
    assert _count(
        "SELECT COUNT(*) FROM events WHERE event_type IN ('news.broadcasted','EventType.NEWS_BROADCASTED')"
    ) == broadcasts_before + 1
    # One publication news card row + its variant row were created.
    assert _count("SELECT COUNT(*) FROM news") == news_before + 2
    assert _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == variants_before + 1

    # One executed event with the authoritative occurrence time.
    action_events = _action_events()
    assert len(action_events) == 1
    action_payload = json.loads(action_events[0]["payload_json"])
    assert action_events[0]["occurred_at"] == _iso(BASE)
    assert action_payload["occurred_at"] == _iso(BASE)
    assert action_payload["occurred_fact_key"] == "world:war:1:began"
    assert action_payload["plot_instance_id"] == "world-war#1"
    assert action_payload["candidate_outcome"] == "READY"
    assert action_payload["market_instance_id"] == war1["instance_id"]

    # Receipt records the real effect (not simulated) and is readable by owner.
    receipt = env.get(f"/news/inventory/receipts/{body1['receipt_id']}", actor="alice")
    assert receipt.status_code == 200, receipt.text
    receipt_effect = receipt.json()["payload"]["world_effect"]
    assert receipt_effect["simulated"] is False
    assert receipt_effect["status"] == "EXECUTED"
    assert receipt_effect["occurred_fact_key"] == "world:war:1:began"
    assert receipt_effect["plot_instance_id"] == "world-war#1"
    assert env.get(f"/news/inventory/receipts/{body1['receipt_id']}", actor="bob").status_code == 404

    # --- Same-key replay and duplicate consume ---------------------------
    counts_after_first = {
        "facts": _count("SELECT COUNT(*) FROM world_fact_records"),
        "instances": _count("SELECT COUNT(*) FROM world_plot_instances"),
        "candidates": _count("SELECT COUNT(*) FROM world_plot_candidates"),
        "publications": _count("SELECT COUNT(*) FROM world_fact_publications"),
        "action_events": len(_action_events()),
        "news": _count("SELECT COUNT(*) FROM news"),
        "variants": _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL"),
        "broadcasts": _count(
            "SELECT COUNT(*) FROM events WHERE event_type IN ('news.broadcasted','EventType.NEWS_BROADCASTED')"
        ),
    }
    replay = _consume(env, war1["instance_id"], key=key1)
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json() == body1
    duplicate = _consume(env, war1["instance_id"], key=f"dup-war1-{uuid4()}")
    assert duplicate.status_code == 409, duplicate.text
    assert "INTERVENTION_ALREADY_CONSUMED" in duplicate.json()["detail"]
    assert {
        "facts": _count("SELECT COUNT(*) FROM world_fact_records"),
        "instances": _count("SELECT COUNT(*) FROM world_plot_instances"),
        "candidates": _count("SELECT COUNT(*) FROM world_plot_candidates"),
        "publications": _count("SELECT COUNT(*) FROM world_fact_publications"),
        "action_events": len(_action_events()),
        "news": _count("SELECT COUNT(*) FROM news"),
        "variants": _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL"),
        "broadcasts": _count(
            "SELECT COUNT(*) FROM events WHERE event_type IN ('news.broadcasted','EventType.NEWS_BROADCASTED')"
        ),
    } == counts_after_first
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 1
    assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'CONSUME'") == 1

    # --- Consume the second authorization: independent, sees the first ----
    resp2 = _consume(env, war2["instance_id"], key=f"consume-war2-{uuid4()}")
    assert resp2.status_code == 200, resp2.text
    effect2 = resp2.json()["world_effect"]
    assert effect2["simulated"] is False
    assert effect2["status"] == "EXECUTED"
    assert effect2["occurred_fact_key"] == "world:war:2:began"
    assert effect2["aftermath_fact_key"] == "world:war:2:armistice"
    assert effect2["plot_instance_id"] == "world-war#2"
    assert effect2["plot_instance_sequence"] == 2
    assert effect2["aftermath_of"] == "world-war#1"
    assert effect2["candidate_id"] == "plot:war:2"
    assert effect2["candidate_outcome"] == "READY"
    assert effect2["publication"]["card_id"]
    assert effect2["effect_ref"].endswith(war2["instance_id"])
    assert _credential_status(war2["credential_id"]) == "USED"

    facts2 = _fact_rows("world:war:2:began")
    assert len(facts2) == 1 and facts2[0]["status"] == "OCCURRED"
    assert len(_fact_rows("world:war:1:began")) == 1  # first war untouched
    attrs2 = json.loads(facts2[0]["attributes_json"])
    assert attrs2["aftermath_of"] == "world-war#1"
    assert attrs2["market_instance_id"] == war2["instance_id"]
    assert attrs2["participants"] == ["polity:east", "polity:west"]

    instances = inst_db.list_instances(template_key="world-war")
    assert [
        (i["instance_id"], i["sequence"], i["participants"], i["aftermath_of"], i["occurred_fact_key"])
        for i in instances
    ] == [
        ("world-war#1", 1, ["polity:north", "polity:south"], None, "world:war:1:began"),
        ("world-war#2", 2, ["polity:east", "polity:west"], "world-war#1", "world:war:2:began"),
    ]
    evaluations = {c["candidate_id"]: c for c in world_plot.evaluate_candidates(now=BASE)}
    assert evaluations["plot:war:1"]["decision"] == "READY"
    assert evaluations["plot:war:1"]["candidate_outcome"] == "READY"
    assert evaluations["plot:war:1"]["instance"]["aftermath_of"] is None
    war2_eval = evaluations["plot:war:2"]
    assert war2_eval["decision"] == "READY"
    assert war2_eval["candidate_outcome"] == "READY"
    assert war2_eval["instance"]["aftermath_of"] == "world-war#1"
    aftermath = war2_eval["instance"]["aftermath"]
    assert aftermath["instance_id"] == "world-war#1"
    assert aftermath["occurred_fact_key"] == "world:war:1:began"
    assert aftermath["occurred_fact_state"] == "PUBLISHED"
    premise_status = {p["premise"]["fact_key"]: p["status"] for p in war2_eval["premises"]}
    assert premise_status == {"world:war:1:began": "TRUE", "world:war:2:began": "TRUE"}
    assert len(_publication_rows("world:war:2:began")) == 1
    assert len(_action_events()) == 2
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 2

    # --- Existing scenario machinery reacts: authored news publishes ------
    _store, _news, engine = make_engine()
    tick(engine, BASE + timedelta(seconds=1))
    assert card_texts("scn:war:1") == ["North and South declare war (first occurrence)."]
    assert card_texts("scn:war:2") == ["East and West declare a second war."]
    assert news_db.get_scenario_state("scn:war:1")["scenario_outcome"] == "SUCCESS"
    assert news_db.get_scenario_state("scn:war:2")["scenario_outcome"] == "SUCCESS"
    texts = feed_texts()
    assert "North and South declare war (first occurrence)." in texts
    assert "East and West declare a second war." in texts
    after_publish = {
        "variants": _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL"),
        "broadcasts": _count(
            "SELECT COUNT(*) FROM events WHERE event_type IN ('news.broadcasted','EventType.NEWS_BROADCASTED')"
        ),
    }
    # The next tick syncs candidate outcomes from the published scenarios.
    tick(engine, BASE + timedelta(seconds=2))
    assert {
        "variants": _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL"),
        "broadcasts": _count(
            "SELECT COUNT(*) FROM events WHERE event_type IN ('news.broadcasted','EventType.NEWS_BROADCASTED')"
        ),
    } == after_publish
    assert inst_db.get_instance("world-war#1")["status"] == "OCCURRED"
    assert inst_db.get_instance("world-war#2")["status"] == "OCCURRED"
    assert plot_events("plot:war:1")[-1]["outcome"] == "SUCCESS"
    assert plot_events("plot:war:2")[-1]["outcome"] == "SUCCESS"
    assert plot_events("plot:war:2")[-1]["instance_id"] == "world-war#2"
    assert len(_action_events()) == 2


# ---------------------------------------------------------------------------
# 2. One destroyed, one consumed; no global lock across identical configs
# ---------------------------------------------------------------------------


def test_one_destroyed_and_one_consumed_authorization(market_env: MarketEnv) -> None:
    env = market_env
    offer1 = _create_offer(env, "destroyable war authorization", _war_action(), price=1000.0)
    offer2 = _create_offer(env, "consumable war authorization", _war_action(), price=1100.0)
    war1 = _purchase(env, offer1["offer_id"])
    war2 = _purchase(env, offer2["offer_id"])

    destroyed = env.post(
        f"/news/inventory/{war1['instance_id']}/destroy",
        actor="alice",
        key=f"destroy-{uuid4()}",
        body={"reason": "anti-war display"},
    )
    assert destroyed.status_code == 200, destroyed.text
    assert destroyed.json()["status"] == "DESTROYED"
    assert destroyed.json()["intervention_voided"] is True
    assert _credential_status(war1["credential_id"]) == "CANCELLED"
    # Destruction writes no world history and creates no plot instance.
    assert _count("SELECT COUNT(*) FROM world_fact_records") == 0
    assert _count("SELECT COUNT(*) FROM world_plot_instances") == 0
    assert _count("SELECT COUNT(*) FROM world_fact_publications") == 0
    assert _action_events() == []

    # The surviving authorization still consumes and becomes occurrence #1.
    consumed = _consume(env, war2["instance_id"], key=f"consume-war2-{uuid4()}")
    assert consumed.status_code == 200, consumed.text
    effect = consumed.json()["world_effect"]
    assert effect["simulated"] is False
    assert effect["occurred_fact_key"] == "world:war:1:began"
    assert effect["plot_instance_id"] == "world-war#1"
    assert effect["aftermath_of"] is None
    assert _fact_rows("world:war:1:began")[0]["status"] == "OCCURRED"
    assert len(_publication_rows("world:war:1:began")) == 1
    assert inst_db.get_instance("world-war#1")["status"] == "OCCURRED"  # cardless occurrence

    # The destroyed authorization stays unusable and cannot consume.
    blocked = _consume(env, war1["instance_id"], key=f"destroyed-consume-{uuid4()}")
    assert blocked.status_code == 409, blocked.text
    assert "INSTANCE_DESTROYED" in blocked.json()["detail"]
    assert _count("SELECT COUNT(*) FROM world_fact_records") == 1
    assert _count("SELECT COUNT(*) FROM world_plot_instances") == 1
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 1
    assert env.cash("alice") == pytest.approx(100_000.0 - 1000.0 - 1100.0)


def test_identical_world_war_configs_auto_number_without_global_lock(market_env: MarketEnv) -> None:
    env = market_env
    offer1 = _create_offer(env, "identical war authorization one", _war_action(), price=1000.0)
    offer2 = _create_offer(env, "identical war authorization two", _war_action(), price=1100.0)
    war1 = _purchase(env, offer1["offer_id"])
    war2 = _purchase(env, offer2["offer_id"])

    first = _consume(env, war1["instance_id"], key=f"auto1-{uuid4()}")
    assert first.status_code == 200, first.text
    second = _consume(env, war2["instance_id"], key=f"auto2-{uuid4()}")
    assert second.status_code == 200, second.text
    effect1 = first.json()["world_effect"]
    effect2 = second.json()["world_effect"]
    assert effect1["occurred_fact_key"] == "world:war:1:began"
    assert effect2["occurred_fact_key"] == "world:war:2:began"
    assert effect1["plot_instance_id"] == "world-war#1"
    assert effect2["plot_instance_id"] == "world-war#2"
    assert effect2["aftermath_of"] == "world-war#1"
    assert effect1["effect_ref"] != effect2["effect_ref"]
    assert [i["aftermath_of"] for i in inst_db.list_instances(template_key="world-war")] == [None, "world-war#1"]
    assert len(_fact_rows("world:war:1:began")) == 1
    assert len(_fact_rows("world:war:2:began")) == 1
    assert len(_action_events()) == 2
    assert _credential_status(war1["credential_id"]) == "USED"
    assert _credential_status(war2["credential_id"]) == "USED"
    assert env.cash("alice") == pytest.approx(100_000.0 - 1000.0 - 1100.0)


# ---------------------------------------------------------------------------
# 3. Unconfigured / invalid actions fail explicitly (no fake receipt)
# ---------------------------------------------------------------------------


def test_unconfigured_or_invalid_world_action_fails_explicitly(market_env: MarketEnv) -> None:
    env = market_env

    def _expect_failure(offer: dict, expected_code: str) -> dict:
        bought = _purchase(env, offer["offer_id"])
        news_before = _count("SELECT COUNT(*) FROM news")
        events_before = _count("SELECT COUNT(*) FROM events")
        resp = _consume(env, bought["instance_id"], key=f"bad-{uuid4()}")
        assert resp.status_code == 409, (expected_code, resp.text)
        assert expected_code in resp.json()["detail"], resp.text
        assert "simulated" not in resp.json()
        # No credential consumption, no consume receipt/event, no world writes.
        assert _credential_status(bought["credential_id"]) == "ACTIVE"
        assert _instance_status(bought["instance_id"]) == "ACTIVE"
        assert _count("SELECT COUNT(*) FROM world_fact_records") == 0
        assert _count("SELECT COUNT(*) FROM world_plot_instances") == 0
        assert _count("SELECT COUNT(*) FROM world_fact_publications") == 0
        assert _action_events() == []
        assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 0
        assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'CONSUME'") == 0
        assert _count("SELECT COUNT(*) FROM news") == news_before
        assert _count("SELECT COUNT(*) FROM events") == events_before
        return bought

    # A holding that declares an intervention kind but has no authored action.
    unconfigured = _create_offer(env, "unconfigured war", None, price=900.0)
    _expect_failure(unconfigured, "WORLD_ACTION_NOT_CONFIGURED")

    # Unknown/extra config field (e.g. an attempted script) is refused.
    extra_field = _create_offer(
        env, "scripted war", {**_war_action(), "script": "run_arbitrary_code()"}, price=910.0
    )
    _expect_failure(extra_field, "WORLD_ACTION_CONFIG_INVALID")

    # Config kind must match the holding's declared kind.
    mismatch = _create_offer(env, "mismatched war", _war_action(kind="CEASEFIRE"), price=920.0)
    _expect_failure(mismatch, "WORLD_ACTION_KIND_MISMATCH")

    # An unknown action kind is not supported even if authored in config.
    nuke_rights = {**WAR_RIGHTS, "intervention_kind": "NUKE_CITY"}
    unsupported = _create_offer(
        env,
        "nuclear war",
        _war_action(kind="NUKE_CITY"),
        price=930.0,
        rights=nuke_rights,
    )
    _expect_failure(unsupported, "WORLD_ACTION_UNSUPPORTED")

    # Missing required fields fail explicitly too.
    no_template = {k: v for k, v in _war_action().items() if k != "template_key"}
    missing = _create_offer(env, "template-less war", no_template, price=940.0)
    _expect_failure(missing, "WORLD_ACTION_CONFIG_INVALID")

    # Candidate fields without an authored scenario card are rejected.
    bad_candidate = _create_offer(
        env, "candidate-less war", _war_action(candidate_id="plot:orphan"), price=950.0
    )
    _expect_failure(bad_candidate, "WORLD_ACTION_CONFIG_INVALID")

    # The HTTP consume request never accepts player-supplied action config.
    configured = _create_offer(env, "configured war", _war_action(), price=960.0)
    bought = _purchase(env, configured["offer_id"])
    injected = _consume(
        env,
        bought["instance_id"],
        key=f"inject-{uuid4()}",
        body={
            "action": "WORLD_WAR_LAUNCH",
            "world_action": _war_action(occurred_fact_key="world:evil:1"),
            "fact_key": "world:evil:1",
            "card_id": "scn:evil",
            "offer_id": configured["offer_id"],
            "occurred_at": "2030-01-01T00:00:00+00:00",
        },
    )
    assert injected.status_code == 400, injected.text
    assert "field is not accepted" in injected.json()["detail"]
    assert _credential_status(bought["credential_id"]) == "ACTIVE"
    assert _fact_rows("world:evil:1") == []
    assert _count("SELECT COUNT(*) FROM world_fact_records") == 0
    assert _instance_status(bought["instance_id"]) == "ACTIVE"
    # After the rejected injection the normal declared-action consume still works.
    ok = _consume(env, bought["instance_id"], key=f"normal-{uuid4()}", body={"action": "WORLD_WAR_LAUNCH"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["world_effect"]["occurred_fact_key"] == "world:war:1:began"


# ---------------------------------------------------------------------------
# 4. Copy / forged receipt / player-supplied config cannot grant consumption
# ---------------------------------------------------------------------------


def test_text_copy_forged_receipt_and_purchase_injection_cannot_consume(market_env: MarketEnv) -> None:
    env = market_env
    offer = _create_offer(env, "copy-protected war dispatch", _war_action(), price=1500.0)
    # A purchase request can not smuggle trusted world-action configuration.
    cash_before = env.cash("alice")
    smuggled = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"smuggle-{uuid4()}",
        body={
            "offer_id": offer["offer_id"],
            "world_action": _war_action(occurred_fact_key="world:smuggled:1"),
            "fact_key": "world:smuggled:1",
            "card_id": "scn:smuggled",
        },
    )
    assert smuggled.status_code == 400, smuggled.text
    assert "field is not accepted" in smuggled.json()["detail"]
    assert env.cash("alice") == pytest.approx(cash_before)
    assert _count("SELECT COUNT(*) FROM news_inventory_instances") == 0
    assert _count("SELECT COUNT(*) FROM rights") == 0

    bought = _purchase(env, offer["offer_id"])
    inst = bought["instance_id"]
    credential_id = bought["credential_id"]

    # Bob copies the exact text into an ordinary card: no instance/credential.
    news = env.news_service()
    copy_card_id, _ = news.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"copied_from": bought["card_id"]},
        symbols=[],
        tags=["copy"],
        actor_id=env.actors["bob"],
    )
    copy_variant_id, _ = news.emit_variant(
        card_id=copy_card_id, author_id=env.actors["bob"], text="copy-protected war dispatch"
    )
    news.deliver_variant(
        variant_id=copy_variant_id,
        to_player_id=env.actors["bob"],
        from_actor_id=env.actors["bob"],
        visibility_level="NORMAL",
        delivery_reason="PURCHASED",
    )
    assert env.get("/news/inventory", actor="bob").json()["count"] == 0
    assert _count("SELECT COUNT(*) FROM news_inventory_instances") == 1
    assert _count("SELECT COUNT(*) FROM rights") == 1

    # Bob cannot consume Alice's holding with the copied card or the instance id.
    bob_try = _consume(env, inst, actor="bob", key=f"bob-copy-{uuid4()}")
    assert bob_try.status_code == 404, bob_try.text
    bob_copy = _consume(env, copy_card_id, actor="bob", key=f"bob-copy-id-{uuid4()}")
    assert bob_copy.status_code == 404, bob_copy.text
    assert _credential_status(credential_id) == "ACTIVE"

    # A forged receipt id is not readable / does not prove anything.
    assert env.get("/news/inventory/receipts/rcpt:forged", actor="alice").status_code == 404
    assert env.get("/news/inventory/receipts/rcpt:forged", actor="bob").status_code == 404

    # Alice's forged "already executed" receipt in a consume body cannot
    # substitute for the real configured action (extra fields refused).
    forged = _consume(
        env,
        inst,
        key=f"forged-{uuid4()}",
        body={
            "world_effect": {
                "action": "WORLD_WAR_LAUNCH",
                "status": "EXECUTED",
                "simulated": False,
                "effect_ref": f"world:WORLD_WAR_LAUNCH:{inst}",
            },
            "fact_key": "world:forged:1",
        },
    )
    assert forged.status_code == 400, forged.text
    assert _credential_status(credential_id) == "ACTIVE"
    assert _fact_rows("world:forged:1") == []
    assert _count("SELECT COUNT(*) FROM world_fact_records") == 0

    # The real holder still consumes once, producing the configured fact.
    real = _consume(env, inst, key=f"real-{uuid4()}")
    assert real.status_code == 200, real.text
    assert real.json()["world_effect"]["occurred_fact_key"] == "world:war:1:began"
    assert real.json()["world_effect"]["simulated"] is False
    assert _credential_status(credential_id) == "USED"
    assert _count("SELECT COUNT(*) FROM right_events WHERE event_type = 'USED'") == 1
    assert _fact_rows("world:forged:1") == []
    assert _fact_rows("world:smuggled:1") == []


# ---------------------------------------------------------------------------
# 5. Failure atomicity: credential + fact roll back; retry succeeds
# ---------------------------------------------------------------------------


def test_failed_or_simulated_effect_rolls_back_credential_and_facts(
    market_env: MarketEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = market_env
    offer = _create_offer(
        env,
        "fragile war authorization",
        _war_action(occurred_fact_key="world:war:fail:began", aftermath_fact_key="world:war:fail:armistice"),
        price=1300.0,
    )
    bought = _purchase(env, offer["offer_id"])
    inst = bought["instance_id"]
    credential_id = bought["credential_id"]

    original_execute = world_intervention.execute_world_action

    def _explode(*args, **kwargs):
        raise RuntimeError("simulated world effect failure")

    monkeypatch.setattr(world_intervention, "execute_world_action", _explode)
    key = f"fail-key-{uuid4()}"
    failed = _consume(env, inst, key=key)
    assert failed.status_code == 500, failed.text
    # The credential was consumed inside the transaction, then rolled back with
    # the failed effect: it is still ACTIVE and no fact/instance/receipt exists.
    assert _credential_status(credential_id) == "ACTIVE"
    assert _instance_status(inst) == "ACTIVE"
    assert _fact_rows("world:war:fail:began") == []
    assert _count("SELECT COUNT(*) FROM world_plot_instances") == 0
    assert _count("SELECT COUNT(*) FROM world_fact_publications") == 0
    assert _action_events() == []
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 0
    assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'CONSUME'") == 0
    assert _count("SELECT COUNT(*) FROM right_events WHERE event_type = 'USED'") == 0

    # The failed request key was released: retrying it after the failure works.
    monkeypatch.setattr(world_intervention, "execute_world_action", original_execute)
    retried = _consume(env, inst, key=key)
    assert retried.status_code == 200, retried.text
    effect = retried.json()["world_effect"]
    assert effect["status"] == "EXECUTED"
    assert effect["simulated"] is False
    assert effect["occurred_fact_key"] == "world:war:fail:began"
    assert _credential_status(credential_id) == "USED"
    assert len(_fact_rows("world:war:fail:began")) == 1
    assert env.cash("alice") == pytest.approx(100_000.0 - 1300.0)

    # A publication failure happens *after* the fact write must roll the fact
    # back as well (no credential consumed with no fact, no fact without success).
    offer2 = _create_offer(
        env,
        "publication-failing war authorization",
        _war_action(occurred_fact_key="world:war:pub:began", aftermath_fact_key="world:war:pub:armistice"),
        price=1400.0,
    )
    bought2 = _purchase(env, offer2["offer_id"])
    inst2 = bought2["instance_id"]
    credential2 = bought2["credential_id"]
    original_publish = world_publication.publish_fact

    def _fail_publication(*args, **kwargs):
        return world_publication.PublicationResult(
            publication_id="wfpubr:failed",
            public_fact_id="wfpub:failed",
            fact_key="world:war:pub:began",
            version=1,
            relation="REPORTS",
            status="FAILED",
            disclosed_at=_iso(BASE),
            error="simulated publication failure",
        )

    monkeypatch.setattr(world_publication, "publish_fact", _fail_publication)
    pub_key = f"pub-fail-{uuid4()}"
    failed_pub = _consume(env, inst2, key=pub_key)
    assert failed_pub.status_code == 500, failed_pub.text
    assert "WORLD_ACTION_PUBLICATION_FAILED" in failed_pub.json()["detail"]
    assert _credential_status(credential2) == "ACTIVE"
    assert _instance_status(inst2) == "ACTIVE"
    assert _fact_rows("world:war:pub:began") == []
    assert _count("SELECT COUNT(*) FROM world_fact_publications WHERE fact_key = 'world:war:pub:began'") == 0
    assert _count("SELECT COUNT(*) FROM world_plot_instances") == 1  # only the earlier successful war
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 1
    assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'CONSUME'") == 1

    monkeypatch.setattr(world_publication, "publish_fact", original_publish)
    retried_pub = _consume(env, inst2, key=pub_key)
    assert retried_pub.status_code == 200, retried_pub.text
    effect2 = retried_pub.json()["world_effect"]
    assert effect2["occurred_fact_key"] == "world:war:pub:began"
    assert effect2["publication"]["status"] in {"PUBLISHED", "ALREADY_PUBLISHED"}
    assert len(_fact_rows("world:war:pub:began")) == 1
    assert len(_publication_rows("world:war:pub:began")) == 1
    assert _credential_status(credential2) == "USED"

    # A hook that claims simulation on the formal path is refused and rolled back.
    offer3 = _create_offer(
        env,
        "simulated-hook war authorization",
        _war_action(occurred_fact_key="world:war:mock:began", aftermath_fact_key="world:war:mock:armistice"),
        price=1500.0,
    )
    bought3 = _purchase(env, offer3["offer_id"])
    mock_inventory = env.inventory_service(
        world_hook=lambda payload: {
            "action": payload["action"],
            "status": "EXECUTED",
            "simulated": True,
            "effect_ref": f"world:mock:{payload['instance_id']}",
        }
    )
    with pytest.raises(MarketError) as excinfo:
        mock_inventory.consume_intervention(env.actors["alice"], bought3["instance_id"])
    assert "WORLD_ACTION_NOT_EXECUTED" in str(excinfo.value)
    assert _credential_status(bought3["credential_id"]) == "ACTIVE"
    assert _instance_status(bought3["instance_id"]) == "ACTIVE"
    assert _fact_rows("world:war:mock:began") == []
    assert _count("SELECT COUNT(*) FROM world_plot_instances") == 2


# ---------------------------------------------------------------------------
# 6. Explicit non-formal simulated fallback vs. the formal HTTP route
# ---------------------------------------------------------------------------


def test_simulated_fallback_requires_explicit_non_formal_flag(market_env: MarketEnv) -> None:
    env = market_env
    offer1 = _create_offer(env, "offline simulated war one", None, price=800.0)
    offer2 = _create_offer(env, "offline simulated war two", None, price=810.0)
    bought1 = _purchase(env, offer1["offer_id"])
    bought2 = _purchase(env, offer2["offer_id"])

    # The formal HTTP route never falls back to simulation for an unconfigured
    # holding; it fails explicitly.
    formal = _consume(env, bought1["instance_id"], key=f"formal-{uuid4()}")
    assert formal.status_code == 409, formal.text
    assert "WORLD_ACTION_NOT_CONFIGURED" in formal.json()["detail"]
    assert _credential_status(bought1["credential_id"]) == "ACTIVE"
    assert _instance_status(bought1["instance_id"]) == "ACTIVE"

    # The same service call from a clearly non-formal caller may explicitly ask
    # for the legacy simulated receipt; it is labelled and writes no world state.
    inventory = env.inventory_service()
    simulated = inventory.consume_intervention(
        env.actors["alice"], bought1["instance_id"], allow_simulated=True
    )
    effect = simulated["world_effect"]
    assert effect["simulated"] is True
    assert effect["executed"] is False
    assert effect["status"] == "SIMULATED"
    assert effect["action"] == "WORLD_WAR_LAUNCH"
    assert effect["effect_ref"] == f"world:simulated:WORLD_WAR_LAUNCH:{bought1['instance_id']}"
    assert "no world fact" in effect["note"]
    assert simulated["status"] == "CONSUMED"
    assert _credential_status(bought1["credential_id"]) == "USED"
    assert _count("SELECT COUNT(*) FROM world_fact_records") == 0
    assert _count("SELECT COUNT(*) FROM world_plot_instances") == 0
    assert _count("SELECT COUNT(*) FROM world_fact_publications") == 0
    assert _action_events() == []
    receipt = env.get(f"/news/inventory/receipts/{simulated['receipt_id']}", actor="alice")
    assert receipt.status_code == 200
    assert receipt.json()["payload"]["world_effect"]["simulated"] is True

    # Without the explicit flag even a direct service call fails explicitly.
    with pytest.raises(MarketError) as excinfo:
        inventory.consume_intervention(env.actors["alice"], bought2["instance_id"])
    assert "WORLD_ACTION_NOT_CONFIGURED" in str(excinfo.value)
    assert _credential_status(bought2["credential_id"]) == "ACTIVE"
    assert _count("SELECT COUNT(*) FROM world_fact_records") == 0


# ---------------------------------------------------------------------------
# 7. RoomEngine wires the real hook used by the formal market consume route
# ---------------------------------------------------------------------------


def test_room_engine_wires_real_world_hook_into_formal_consume(
    market_env: MarketEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = market_env
    offer = _create_offer(env, "engine-wired war authorization", _war_action(), price=1700.0)
    bought = _purchase(env, offer["offer_id"])

    engine = RoomEngine(env.room)
    engine.news_service = env.news_service()
    engine.event_store = SqliteEventStore()
    engine.world_intervention_hook = engine._make_world_intervention_hook()
    assert callable(engine.world_intervention_hook)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: engine)

    resp = _consume(env, bought["instance_id"], key=f"engine-{uuid4()}")
    assert resp.status_code == 200, resp.text
    effect = resp.json()["world_effect"]
    assert effect["status"] == "EXECUTED"
    assert effect["simulated"] is False
    assert effect["occurred_fact_key"] == "world:war:1:began"
    assert effect["plot_instance_id"] == "world-war#1"
    assert effect["publication"]["card_id"]
    assert _fact_rows("world:war:1:began")[0]["status"] == "OCCURRED"
    assert inst_db.get_instance("world-war#1") is not None
    assert _credential_status(bought["credential_id"]) == "USED"

    # The route picks up the engine hook: a failing engine hook rolls back the
    # credential and writes no fact; the same key succeeds once restored.
    offer2 = _create_offer(
        env,
        "engine-failing war authorization",
        _war_action(occurred_fact_key="world:war:engine:began", aftermath_fact_key="world:war:engine:armistice"),
        price=1800.0,
    )
    bought2 = _purchase(env, offer2["offer_id"])
    real_hook = engine.world_intervention_hook

    def _failing_hook(payload):
        raise RuntimeError("engine world hook failed")

    engine.world_intervention_hook = _failing_hook
    key = f"engine-fail-{uuid4()}"
    failed = _consume(env, bought2["instance_id"], key=key)
    assert failed.status_code == 500, failed.text
    assert _credential_status(bought2["credential_id"]) == "ACTIVE"
    assert _instance_status(bought2["instance_id"]) == "ACTIVE"
    assert _fact_rows("world:war:engine:began") == []
    assert _count("SELECT COUNT(*) FROM world_plot_instances") == 1
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'CONSUMED'") == 1

    engine.world_intervention_hook = real_hook
    retried = _consume(env, bought2["instance_id"], key=key)
    assert retried.status_code == 200, retried.text
    assert retried.json()["world_effect"]["occurred_fact_key"] == "world:war:engine:began"
    assert retried.json()["world_effect"]["plot_instance_id"] == "world-war#2"
    assert retried.json()["world_effect"]["aftermath_of"] == "world-war#1"
    assert _credential_status(bought2["credential_id"]) == "USED"
    assert _fact_rows("world:war:engine:began")[0]["status"] == "OCCURRED"
