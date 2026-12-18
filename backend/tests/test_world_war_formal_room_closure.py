"""P1 formal-room world-war closure (设计 24 §三.2 / §四).

The whole chain runs through production entry points in an isolated real room:

Studio template import (HTTP) -> ``POST /rooms`` -> pin template into the room
-> frozen snapshot store items -> black-market catalog/purchase -> resale ->
destroy receipt -> inventory consume (real ``RoomEngine`` world-action hook) ->
world fact / plot instance / direct world-fact report -> natural news
scheduler tick -> authored war card delivery plan + system guidance -> real
default bot cohorts and production market maker (mm:1) -> real orders,
matching fills and traces -> idempotent retries / room restart / duplicate
consume -> second war occurrence and aftermath history.

Single-owner reaction rule: a world action linked to an authored scenario card
keeps the direct fact report broadcast as a real report/delivery but does not
run a bot reactor of its own; the authored scenario card's delivery plan and
system guidance own the one economic reaction for that occurrence.  The test
never calls ``maybe_react``/``react_to_delivery``/MM submit methods itself.
LLM calls are disabled (LlmClient patched by the formal harness plus an
autouse guard on ``commonbot._llm_decide_from_news``).
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any, Dict, Iterable, List, Optional
from uuid import uuid4

import pytest

from market_reaction_support import card, in_room, package, query
from room_scenario_support import RoomTestEnv
from world_template_support import EPOCH

from ifrontier.app import room_engine
from ifrontier.services.commonbot_emergency import CommonBotEmergencyRunner
from ifrontier.services import world_publication
from ifrontier.services.world_intervention import build_world_hook


# Capture production runner methods before RoomTestEnv installs its no-op
# offline guards.  The formal world-war test restores them for the reaction
# phase so real scheduler broadcasts drive the natural bot reactions.
_REAL_MAYBE_REACT = CommonBotEmergencyRunner.maybe_react
_REAL_MAYBE_REACT_ON_OPEN = CommonBotEmergencyRunner.maybe_react_on_market_open
_REAL_REACT_TO_DELIVERY = CommonBotEmergencyRunner.react_to_delivery

WAR_RIGHTS = {
    "hold": True,
    "resale": True,
    "cite": True,
    "verify": True,
    "disclose": True,
    "intervene": True,
    "intervention_kind": "WORLD_WAR_LAUNCH",
}
WAR1_TEXT = "世界大战爆发：NEURALINK 与 BLUEGOLD 供应链中断，市场进入紧急状态。"
WAR2_TEXT = "第二场世界大战爆发：NEURALINK 与 BLUEGOLD 再次陷入停摆。"
WAR1_CARD_LOCAL = "war1_notice"
WAR2_CARD_LOCAL = "war2_notice"
WAR1_GUIDANCE_ID = "formal-world-war-1-guidance"
WAR2_GUIDANCE_ID = "formal-world-war-2-guidance"
SYMBOL = "NEURALINK"
ALICE_CASH = 1_000_000.0
BOB_CASH = 100_000.0
ALPHA_PRICE = 3_000.0
BETA_PRICE = 3_200.0
GAMMA_PRICE = 3_100.0
DELTA_PRICE = 3_300.0
RESALE_PRICE = 2_500.0
TOTAL_AUTH_SPEND = ALPHA_PRICE + BETA_PRICE + GAMMA_PRICE + DELTA_PRICE
BOT_ACCOUNTS = (
    "bot:ret:1",
    "bot:ret:2",
    "bot:ret:3",
    "bot:inst:1",
    "bot:inst:2",
    "bot:inst:3",
)
GUIDED_BUYER = "bot:inst:1"
GUIDED_SELLER = "bot:inst:3"


@pytest.fixture(autouse=True)
def _no_llm_calls(monkeypatch) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []

    def _forbidden(**kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        raise AssertionError("formal world-war acceptance must not call an LLM")

    monkeypatch.setattr("ifrontier.services.commonbot._llm_decide_from_news", _forbidden)
    yield calls
    assert calls == []


@pytest.fixture
def formal_room(tmp_path, monkeypatch):
    """Real FastAPI/auth/RoomManager/schedulers with the real runner restored.

    ``RoomTestEnv`` intentionally swaps the common-bot runner methods to
    no-ops for unrelated formal-room tests.  This fixture restores the real
    production methods, keeps the LLM client offline, and pins only periodic
    random-news timers so the deterministic authored war cards are the sole
    broadcast exposures under test.
    """

    env = RoomTestEnv(tmp_path, monkeypatch)
    monkeypatch.delenv("IF_MARKET_MAKER_TRACE", raising=False)
    monkeypatch.setattr(CommonBotEmergencyRunner, "maybe_react", _REAL_MAYBE_REACT)
    monkeypatch.setattr(
        CommonBotEmergencyRunner,
        "maybe_react_on_market_open",
        _REAL_MAYBE_REACT_ON_OPEN,
    )
    monkeypatch.setattr(
        CommonBotEmergencyRunner,
        "react_to_delivery",
        _REAL_REACT_TO_DELIVERY,
    )
    far_future = EPOCH.replace(year=9999)

    def _pin_noise(room: str) -> None:
        engine = room_engine.room_manager.get_room_engine(room)
        if engine is None:
            return
        news_engine = getattr(engine, "news_tick_engine", None)
        if news_engine is None:
            return
        news_engine._small_news_interval_seconds = 10**12
        news_engine._chain_interval_seconds = 10**12
        news_engine._last_small_news_at = far_future
        news_engine._last_chain_at = far_future

    env._apply_pressure_control = _pin_noise  # type: ignore[method-assign]
    try:
        yield env
    finally:
        env.teardown()


# ---------------------------------------------------------------------------
# Local read helpers (never hand-write business state)
# ---------------------------------------------------------------------------


def _count(room: str, sql: str, params: Iterable[Any] = ()) -> int:
    rows = query(room, sql, params)
    if not rows:
        return 0
    value = rows[0].get("n")
    return int(value or 0)


def _rows(room: str, sql: str, params: Iterable[Any] = ()) -> List[Dict[str, Any]]:
    return query(room, sql, params)


def _one(room: str, sql: str, params: Iterable[Any] = ()) -> Optional[Dict[str, Any]]:
    rows = query(room, sql, params)
    return rows[0] if rows else None


def _event_count(room: str, event_type: str) -> int:
    return _count(room, "SELECT COUNT(*) AS n FROM events WHERE event_type = ?", (event_type,))


def _broadcast_count(room: str, variant_id: str) -> int:
    return _count(
        room,
        "SELECT COUNT(*) AS n FROM events WHERE event_type IN ('news.broadcasted','EventType.NEWS_BROADCASTED') "
        "AND json_extract(payload_json, '$.variant_id') = ?",
        (variant_id,),
    )


def _traces_for_variant(room: str, variant_id: str) -> List[Dict[str, Any]]:
    return _rows(
        room,
        "SELECT trace_id, role, account_id, variant_id, guidance_id, outcome, noticed "
        "FROM market_reaction_traces WHERE variant_id = ? ORDER BY rowid ASC",
        (variant_id,),
    )


def _format_guidance(guidance_id: str, *, war_index: int) -> Dict[str, Any]:
    label = "第一场" if war_index == 1 else "第二场"
    return {
        "id": guidance_id,
        "targets": [
            {
                "role": "market_maker",
                "decision": "widen_spread",
                "symbols": [SYMBOL],
                "spread_multiplier": 3.0,
                "size_multiplier": 0.4,
                "rounds": 1,
                "ttl_seconds": 900,
                "audience": "public",
                "note": f"{label}世界大战公告：做市商扩大 {SYMBOL} 价差并缩量",
            },
            {
                "role": "institution",
                "decision": "contrarian",
                "symbols": [SYMBOL],
                "size_multiplier": 1.2,
                "ttl_seconds": 900,
                "audience": "public",
                "account_id": GUIDED_BUYER,
                "note": f"{label}世界大战：机构反向买入 {SYMBOL}",
            },
            {
                "role": "institution",
                "decision": "chase",
                "symbols": [SYMBOL],
                "size_multiplier": 1.5,
                "ttl_seconds": 900,
                "audience": "public",
                "account_id": GUIDED_SELLER,
                "note": f"{label}世界大战：机构追跌卖出 {SYMBOL}",
            },
        ],
    }


def _broadcast_plan(plan_id: str) -> Dict[str, Any]:
    return {
        "plan_id": plan_id,
        "story_key": plan_id,
        "steps": [
            {
                "step_id": "public-broadcast",
                "version": "success",
                "channel": "broadcast",
                "delay_seconds": 0,
                "effective_delay_seconds": 0,
            }
        ],
    }


def _world_war_action(
    *,
    card_local: str,
    war_index: int,
) -> Dict[str, Any]:
    premises = [{"type": "fact_occurred", "fact_key": "world:war:1:began"}]
    if war_index == 2:
        premises.append({"type": "fact_occurred", "fact_key": "world:war:2:began"})
    action: Dict[str, Any] = {
        "version": 1,
        "kind": "WORLD_WAR_LAUNCH",
        "template_key": "world-war",
        "participants": ["polity:north", "polity:south"],
        "fact_prefix": "world:war",
        "subject": "world:war",
        "scope": ["world:war", f"company:{SYMBOL}"],
        "attributes": {"severity": "global", "war_index": war_index},
        "aftermath_of": "auto" if war_index == 1 else "world-war#1",
        "card_id": card_local,
        "candidate_id": f"plot:world-war:{war_index}",
        "premises": premises,
        "publication": {
            "summary": f"World war {war_index} has begun: {SYMBOL} supply chains are disrupted.",
            "kind": "WORLD_EVENT",
            "symbols": [SYMBOL],
            "tags": ["world_war", "world_fact_report"],
            "public_attributes": {"severity": "global", "war_index": war_index},
        },
    }
    return action


def _spare_action() -> Dict[str, Any]:
    return {
        "version": 1,
        "kind": "WORLD_WAR_LAUNCH",
        "template_key": "world-war-reserve",
        "participants": ["polity:spare"],
        "fact_prefix": "world:reserve-war",
        "subject": "world:reserve-war",
        "scope": ["world:reserve-war"],
        "attributes": {"severity": "reserve"},
        "aftermath_of": "auto",
        "publication": {
            "summary": "A reserve world war has begun.",
            "kind": "WORLD_EVENT",
            "symbols": [SYMBOL],
            "tags": ["world_war", "world_fact_report"],
        },
    }


def _store_item(description: str, action: Dict[str, Any], *, price: float) -> Dict[str, Any]:
    return {
        "kind": "WORLD_EVENT",
        "price_cash": float(price),
        "description": description,
        "requires_symbols": False,
        "trigger_mode": "IMMEDIATE",
        "tags": ["world_war", "authorization"],
        "rarity": "RARE",
        "enabled": True,
        "chain_defaults": {
            "rights": dict(WAR_RIGHTS),
            "intervention_kind": "WORLD_WAR_LAUNCH",
            "world_action": action,
        },
    }


def _formal_world_war_package() -> Dict[str, Any]:
    war1_guidance = _format_guidance(WAR1_GUIDANCE_ID, war_index=1)
    war2_guidance = _format_guidance(WAR2_GUIDANCE_ID, war_index=2)
    war1_card = card(
        WAR1_CARD_LOCAL,
        kind="WORLD_EVENT",
        text=WAR1_TEXT,
        symbols=[SYMBOL],
        tags=["scenario", "world_war"],
        guidance=war1_guidance,
        delivery_plan=_broadcast_plan("plan:formal-war-1"),
        schedule_offset=60,
        world_v1={
            "world_fact": {
                "fact_key": "world:war:1:began",
                "status": ["OCCURRED"],
            }
        },
    )
    war2_card = card(
        WAR2_CARD_LOCAL,
        kind="WORLD_EVENT",
        text=WAR2_TEXT,
        symbols=[SYMBOL],
        tags=["scenario", "world_war"],
        guidance=war2_guidance,
        delivery_plan=_broadcast_plan("plan:formal-war-2"),
        schedule_offset=200,
        world_v1={
            "world_fact": [
                {"fact_key": "world:war:1:began", "status": ["OCCURRED"]},
                {"fact_key": "world:war:2:began", "status": ["OCCURRED"]},
            ]
        },
    )
    pkg = package([war1_card, war2_card])
    pkg["background_story"] = "Formal room world-war closure scenario."
    pkg["worldview"] = {
        "featured_symbols": [SYMBOL, "BLUEGOLD"],
        "market_open_note": "开市",
        "market_close_note": "闭市",
        "holiday_note": "假日",
        "overview_note": "世界大战正式房间",
    }
    pkg["news_store_items"] = [
        _store_item(
            "world-war authorization alpha",
            _world_war_action(card_local=WAR1_CARD_LOCAL, war_index=1),
            price=ALPHA_PRICE,
        ),
        _store_item(
            "world-war authorization beta",
            _world_war_action(card_local=WAR2_CARD_LOCAL, war_index=2),
            price=BETA_PRICE,
        ),
        _store_item(
            "world-war authorization gamma",
            _spare_action(),
            price=GAMMA_PRICE,
        ),
        _store_item(
            "world-war authorization delta",
            _spare_action(),
            price=DELTA_PRICE,
        ),
    ]
    return pkg


# ---------------------------------------------------------------------------
# Formal-room scenario
# ---------------------------------------------------------------------------


def _setup_formal_room(env: RoomTestEnv) -> Dict[str, Any]:
    """Import a Studio template, open a real room and pin the template."""

    pkg = _formal_world_war_package()
    template_id = f"tpl:formal-ww-{uuid4().hex[:8]}"
    studio_header_room = env.new_room_id("studio")
    imported = env.request(
        "POST",
        "/world-studio/templates/import",
        room=studio_header_room,
        admin=True,
        expect=200,
        json={
            "actor_id": "author",
            "package": pkg,
            "template_id": template_id,
            "publish": True,
        },
    ).json()
    assert imported["action"] == "published"
    version = int(imported["version"])

    room = env.create_room(tag="formal-ww")
    prepared = env.request(
        "POST",
        f"/world-studio/rooms/{room}/template",
        room=room,
        admin=True,
        expect=200,
        json={
            "actor_id": "author",
            "template_id": template_id,
            "template_version": version,
        },
    ).json()
    assert prepared["action"] == "prepared"
    assert prepared["source"] == "template"
    assert prepared["snapshot"]["template_id"] == template_id
    assert prepared["snapshot"]["template_version"] == version
    env.setup_players(room, {"user:alice": ALICE_CASH, "user:bob": BOB_CASH})

    war1_card_id = next(
        c["card_id"] for c in prepared["snapshot"]["cards"] if c["local_id"] == WAR1_CARD_LOCAL
    )
    war2_card_id = next(
        c["card_id"] for c in prepared["snapshot"]["cards"] if c["local_id"] == WAR2_CARD_LOCAL
    )
    return {
        "room": room,
        "template_id": template_id,
        "version": version,
        "war1_card_id": war1_card_id,
        "war2_card_id": war2_card_id,
        "snapshot": prepared["snapshot"],
    }


def _get_catalog_and_buy(env: RoomTestEnv, room: str) -> Dict[str, Dict[str, Any]]:
    catalog = env.request(
        "GET", "/news/market/catalog", room=room, actor="user:alice", expect=200
    ).json()
    offers = {item["description"]: item for item in catalog["items"]}
    assert set(offers) == {
        "world-war authorization alpha",
        "world-war authorization beta",
        "world-war authorization gamma",
        "world-war authorization delta",
    }
    bought: Dict[str, Dict[str, Any]] = {}
    for desc, offer in offers.items():
        response = env.request(
            "POST",
            "/news/market/purchase",
            room=room,
            actor="user:alice",
            expect=200,
            json={
                "offer_id": offer["offer_id"],
                "request_key": f"formal-buy-{desc}",
            },
        )
        bought[desc] = response.json()
    # Same-key purchase replay does not create another holding or charge.
    alpha_offer = offers["world-war authorization alpha"]
    replay = env.request(
        "POST",
        "/news/market/purchase",
        room=room,
        actor="user:alice",
        expect=200,
        json={
            "offer_id": alpha_offer["offer_id"],
            "request_key": "formal-buy-world-war authorization alpha",
        },
    )
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json()["instance_id"] == bought["world-war authorization alpha"]["instance_id"]
    return bought


def _consume(
    env: RoomTestEnv,
    room: str,
    instance_id: str,
    *,
    key: str,
    expect: int = 200,
):
    return env.request(
        "POST",
        f"/news/inventory/{instance_id}/consume",
        room=room,
        actor="user:alice",
        expect=expect,
        json={"action": "WORLD_WAR_LAUNCH", "request_key": key},
    )


def test_world_war_formal_room_closure_and_duplicate_guards(formal_room) -> None:
    env: RoomTestEnv = formal_room
    setup = _setup_formal_room(env)
    room = setup["room"]
    war1_card_id = setup["war1_card_id"]
    war2_card_id = setup["war2_card_id"]
    assert setup["snapshot"]["cards"][0]["success_criteria"]["delivery_plan"]

    # Production room started with all schedulers; mm:1 seeds real liquidity.
    env.assert_production_schedulers_running(room)

    # Watch the initial market maker tick produce resting quotes for the test
    # symbol before any authored broadcast occurs.
    env.wait_until(
        lambda: _count(
            room,
            "SELECT COUNT(*) AS n FROM orders WHERE account_id = 'mm:1' "
            "AND symbol = ? AND status IN ('OPEN','PARTIAL_FILLED')",
            (SYMBOL,),
        )
        >= 2,
        timeout=25,
        description="production mm:1 baseline quotes",
    )
    assert _count(
        room,
        "SELECT COUNT(*) AS n FROM market_trades WHERE symbol = ? AND quantity > 0",
        (SYMBOL,),
    ) == 0

    bought = _get_catalog_and_buy(env, room)
    alpha = bought["world-war authorization alpha"]
    beta = bought["world-war authorization beta"]
    gamma = bought["world-war authorization gamma"]
    delta = bought["world-war authorization delta"]
    assert len({p["instance_id"] for p in bought.values()}) == 4
    assert len({p["credential_id"] for p in bought.values()}) == 4

    # Trusted config reached the offer content with the *remapped* card id.
    with in_room(room):
        from ifrontier.services.world_template_common import card_instance_id

        assert card_instance_id(room, WAR1_CARD_LOCAL) == war1_card_id
        assert card_instance_id(room, WAR2_CARD_LOCAL) == war2_card_id
        offer_contents = [
            json.loads(row["content_json"])
            for row in _rows(room, "SELECT content_json FROM news_market_offers ORDER BY rowid ASC")
        ]
        content = next(
            c for c in offer_contents if c.get("description") == "world-war authorization alpha"
        )
        assert content["chain_defaults"]["world_action"]["card_id"] == war1_card_id
        report_link = _one(
            room,
            "SELECT candidate_id FROM world_plot_candidates WHERE candidate_id = 'plot:world-war:1'",
        )
        assert report_link is None  # candidate is registered only at consume

    # Resale gamma to Bob; Alice keeps history-only, Bob gets a live right.
    transfer = env.request(
        "POST",
        f"/news/inventory/{gamma['instance_id']}/transfer",
        room=room,
        actor="user:alice",
        expect=200,
        json={
            "to_user_id": "user:bob",
            "price_cash": RESALE_PRICE,
            "request_key": "formal-resale-gamma",
        },
    )
    assert transfer.json()["to_user_id"] == "user:bob"

    # Destroy delta through the real destroy flow; receipt is holder-visible.
    destroyed = env.request(
        "POST",
        f"/news/inventory/{delta['instance_id']}/destroy",
        room=room,
        actor="user:alice",
        expect=200,
        json={"reason": "public anti-war display", "request_key": "formal-destroy-delta"},
    ).json()
    receipt_id = destroyed["receipt_id"]
    assert destroyed["status"] == "DESTROYED"
    assert destroyed["intervention_voided"] is True
    alice_receipt = env.request(
        "GET",
        f"/news/inventory/receipts/{receipt_id}",
        room=room,
        actor="user:alice",
        expect=200,
    )
    assert alice_receipt.json()["receipt_type"] == "DESTROY"
    assert alice_receipt.json()["payload"]["status"] == "DESTROYED"
    env.request(
        "GET",
        f"/news/inventory/receipts/{receipt_id}",
        room=room,
        actor="user:bob",
        expect=404,
    )

    # --- War 1: consume at t=50; fact/instance/publication commit now. -----
    env.set_clock(room, EPOCH + timedelta(seconds=50))
    consume_key_1 = f"formal-consume-war1-{uuid4().hex[:8]}"
    consumed1 = _consume(
        env, room, alpha["instance_id"], key=consume_key_1, expect=200
    ).json()
    effect1 = consumed1["world_effect"]
    assert effect1["status"] == "EXECUTED" and effect1["simulated"] is False
    assert effect1["occurred_fact_key"] == "world:war:1:began"
    assert effect1["plot_instance_id"] == "world-war#1"
    assert effect1["scenario_card_id"] == war1_card_id
    assert effect1["candidate_id"] == "plot:world-war:1"
    assert effect1["publication"]["status"] == "PUBLISHED"
    report1_card_id = effect1["publication"]["card_id"]
    report1_variant_id = effect1["publication"]["variant_id"]
    assert report1_card_id and report1_variant_id

    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records WHERE fact_key='world:war:1:began' AND status='OCCURRED'") == 1
    assert _one(room, "SELECT sequence FROM world_plot_instances WHERE instance_id='world-war#1'") == {"sequence": 1}
    assert _one(
        room,
        "SELECT outcome FROM world_plot_candidates WHERE candidate_id='plot:world-war:1'",
    ) == {"outcome": "READY"}
    assert _one(
        room,
        "SELECT json_extract(attributes_json, '$.scenario_card_id') AS card_id "
        "FROM world_fact_records WHERE fact_key='world:war:1:began'",
    ) == {"card_id": war1_card_id}
    assert _count(room, "SELECT COUNT(*) AS n FROM events WHERE event_type='world.action.executed'") == 1
    assert _broadcast_count(room, report1_variant_id) == 1
    # The direct report broadcast reached users but did not itself run any bot
    # reaction, because the linked authored card owns the single reaction.
    assert _count(
        room,
        "SELECT COUNT(*) AS n FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'bot:inst:1'",
        (report1_variant_id,),
    ) == 1
    assert _traces_for_variant(room, report1_variant_id) == []
    assert _event_count(room, "world.fact.reacted") == 0
    assert _count(room, "SELECT COUNT(*) AS n FROM market_reaction_traces WHERE role='trader'") == 0
    assert _count(room, "SELECT COUNT(*) AS n FROM orders WHERE account_id LIKE 'bot:%'") == 0

    # --- War 1 card becomes due at t=60: delivery plan + guidance + bots. ---
    env.set_clock(room, EPOCH + timedelta(seconds=60))
    env.wait_until(
        lambda: _one(
            room,
            "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL",
            (war1_card_id,),
        ),
        timeout=25,
        description="war1 scenario card runtime version",
    )
    env.wait_until(
        lambda: _count(
            room,
            "SELECT COUNT(*) AS n FROM market_reaction_traces WHERE role='trader' AND variant_id = "
            "(SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL LIMIT 1)",
            (war1_card_id,),
        )
        >= len(BOT_ACCOUNTS),
        timeout=25,
        description="all default bot cohorts reacted to war1 notice",
    )
    war1_variant = _one(
        room,
        "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL",
        (war1_card_id,),
    )["variant_id"]
    assert _one(room, "SELECT scenario_outcome FROM news WHERE card_id = ? AND variant_id IS NULL", (war1_card_id,)) == {
        "scenario_outcome": "SUCCESS"
    }
    assert _broadcast_count(room, war1_variant) == 1
    assert _count(
        room,
        "SELECT COUNT(*) AS n FROM news_deliveries WHERE variant_id = ? AND to_player_id IN ('bot:inst:1','bot:inst:3')",
        (war1_variant,),
    ) == 2
    war1_traces = _traces_for_variant(room, war1_variant)
    assert {t["account_id"] for t in war1_traces if t["role"] == "trader"} == set(BOT_ACCOUNTS)
    assert len([t for t in war1_traces if t["role"] == "trader"]) == len(BOT_ACCOUNTS)
    assert {t["account_id"] for t in war1_traces if t["role"] == "market_maker"} <= {"mm:1"}
    # Trusted guidance was applied to the exact configured targets only.
    for trace in war1_traces:
        if trace["role"] == "trader":
            detail = _one(
                room,
                "SELECT judgment_json, orders_json, fills_json, guidance_id FROM market_reaction_traces WHERE trace_id = ?",
                (trace["trace_id"],),
            )
            assert detail is not None
            judgment = json.loads(detail["judgment_json"])
            decisions = judgment.get("decisions") or []
            assert decisions
            guided = any(bool(d.get("guidance_applied")) for d in decisions)
            if trace["account_id"] in {GUIDED_BUYER, GUIDED_SELLER}:
                assert guided is True
                assert trace["guidance_id"] == WAR1_GUIDANCE_ID
                if trace["account_id"] == GUIDED_BUYER:
                    assert any(d.get("action") == "BUY" for d in decisions)
                else:
                    assert any(d.get("action") == "SELL" for d in decisions)
            else:
                assert trace["guidance_id"] in (None, "")
            orders = json.loads(detail["orders_json"])
            if orders:
                assert len(orders) <= 1
                assert orders[0]["symbol"] == SYMBOL

    env.wait_until(
        lambda: _rows(
            room,
            "SELECT trace_id FROM market_reaction_traces WHERE role='market_maker' AND guidance_id = ?",
            (WAR1_GUIDANCE_ID,),
        ),
        timeout=25,
        description="mm:1 guided reaction trace for war1",
    )
    mm1_trace = _one(
        room,
        "SELECT * FROM market_reaction_traces WHERE role='market_maker' AND guidance_id = ? ORDER BY rowid DESC LIMIT 1",
        (WAR1_GUIDANCE_ID,),
    )
    mm1_judgment = json.loads(mm1_trace["judgment_json"])
    assert mm1_judgment["guidance_applied"]
    mm1_quotes = {q["symbol"]: q for q in mm1_judgment["quotes"]}
    assert SYMBOL in mm1_quotes
    quote = mm1_quotes[SYMBOL]
    assert quote["spread_multiplier"] == pytest.approx(3.0)
    assert quote["size_multiplier"] == pytest.approx(0.4)
    assert quote["effective_spread"] == pytest.approx(min(0.20, quote["base_spread"] * 3.0), rel=1e-6)
    assert quote["guidance_issuance_ids"]
    all_war1_traces = _traces_for_variant(room, war1_variant)
    assert len([t for t in all_war1_traces if t["role"] == "trader"]) == len(BOT_ACCOUNTS)
    assert len([t for t in all_war1_traces if t["role"] == "market_maker"]) == 1
    war1_trace_total = len(all_war1_traces)
    # One reaction trace per effective card exposure; no duplicate direct report reaction.
    assert _traces_for_variant(room, report1_variant_id) == []

    # Real orders/fills happened among bots and/or production liquidity.
    env.wait_until(
        lambda: _count(room, "SELECT COUNT(*) AS n FROM market_trades WHERE symbol = ? AND quantity > 0", (SYMBOL,)) > 0,
        timeout=25,
        description="real war1 matching fills",
    )
    assert _count(room, "SELECT COUNT(*) AS n FROM orders WHERE account_id LIKE 'bot:%' AND symbol = ?", (SYMBOL,)) > 0
    assert _count(
        room,
        "SELECT COUNT(*) AS n FROM events WHERE event_type IN ('trade.executed','EventType.TRADE_EXECUTED')",
    ) > 0

    # Repeat-clock/tick path: no extra card version, broadcast, reaction or order.
    traces_after_war1 = _count(room, "SELECT COUNT(*) AS n FROM market_reaction_traces")
    orders_after_war1 = _count(room, "SELECT COUNT(*) AS n FROM orders WHERE account_id LIKE 'bot:%'")
    env.set_clock(room, EPOCH + timedelta(seconds=62))

    # --- Same-key consume replay + different-key duplicate consume (409). ---
    replay_consume = _consume(env, room, alpha["instance_id"], key=consume_key_1, expect=200)
    assert replay_consume.headers.get("Idempotent-Replayed") == "true"
    assert replay_consume.json()["world_effect"]["occurred_fact_key"] == "world:war:1:began"
    assert _consume(
        env, room, alpha["instance_id"], key=f"formal-consume-war1-dup-{uuid4().hex[:6]}", expect=409
    )
    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records WHERE fact_key='world:war:1:began'") == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM events WHERE event_type='world.action.executed'") == 1

    # --- Real room restart: frozen snapshot/state survives without replay. --
    env.restart_server(rooms=[room])
    env.attach_presence(room)
    env.assert_production_schedulers_running(room)
    env.set_clock(room, EPOCH + timedelta(seconds=75))
    env.wait_until(
        lambda: _count(
            room,
            "SELECT COUNT(*) AS n FROM orders WHERE account_id = 'mm:1' "
            "AND symbol = ? AND status IN ('OPEN','PARTIAL_FILLED')",
            (SYMBOL,),
        )
        >= 2,
        timeout=25,
        description="mm:1 baseline after restart",
    )
    env.wait_until(
        lambda: _count(room, "SELECT COUNT(*) AS n FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (war1_card_id,)) == 1,
        timeout=10,
        description="war1 variant survives restart without duplicate",
    )
    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records WHERE fact_key='world:war:1:began'") == 1
    assert _broadcast_count(room, war1_variant) == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM events WHERE event_type='world.action.executed'") == 1
    assert _one(room, "SELECT status FROM rights WHERE credential_id = ?", (alpha["credential_id"],)) == {"status": "USED"}
    assert _count(room, "SELECT COUNT(*) AS n FROM market_reaction_traces WHERE variant_id = ?", (war1_variant,)) == war1_trace_total
    assert _count(room, "SELECT COUNT(*) AS n FROM market_reaction_traces") == traces_after_war1
    # No duplicate bot orders from restart.
    assert _count(room, "SELECT COUNT(*) AS n FROM orders WHERE account_id LIKE 'bot:%'") == orders_after_war1

    # --- War 2: second independent authorization at t=150. ------------------
    env.set_clock(room, EPOCH + timedelta(seconds=150))
    consumed2 = _consume(
        env,
        room,
        beta["instance_id"],
        key=f"formal-consume-war2-{uuid4().hex[:8]}",
        expect=200,
    ).json()
    effect2 = consumed2["world_effect"]
    assert effect2["status"] == "EXECUTED" and effect2["simulated"] is False
    assert effect2["occurred_fact_key"] == "world:war:2:began"
    assert effect2["plot_instance_id"] == "world-war#2"
    assert effect2["aftermath_of"] == "world-war#1"
    assert effect2["scenario_card_id"] == war2_card_id
    assert effect2["candidate_id"] == "plot:world-war:2"
    report2_variant_id = effect2["publication"]["variant_id"]
    assert _broadcast_count(room, report2_variant_id) == 1
    assert _traces_for_variant(room, report2_variant_id) == []
    assert _event_count(room, "world.fact.reacted") == 0

    instances = _rows(
        room,
        "SELECT instance_id, sequence, aftermath_of_instance_id, occurred_fact_key, status "
        "FROM world_plot_instances ORDER BY sequence ASC",
    )
    assert [(r["instance_id"], r["sequence"], r["aftermath_of_instance_id"], r["occurred_fact_key"], r["status"]) for r in instances] == [
        ("world-war#1", 1, None, "world:war:1:began", "OCCURRED"),
        ("world-war#2", 2, "world-war#1", "world:war:2:began", "ACTIVE"),
    ]

    env.set_clock(room, EPOCH + timedelta(seconds=200))
    env.wait_until(
        lambda: _one(
            room,
            "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL",
            (war2_card_id,),
        ),
        timeout=25,
        description="war2 scenario card runtime version",
    )
    env.wait_until(
        lambda: _count(
            room,
            "SELECT COUNT(*) AS n FROM market_reaction_traces WHERE role='trader' AND variant_id = "
            "(SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL LIMIT 1)",
            (war2_card_id,),
        )
        >= len(BOT_ACCOUNTS),
        timeout=25,
        description="all default bot cohorts reacted to war2 notice",
    )
    war2_variant = _one(
        room,
        "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL",
        (war2_card_id,),
    )["variant_id"]
    assert _broadcast_count(room, war2_variant) == 1
    war2_traces = _traces_for_variant(room, war2_variant)
    assert {t["account_id"] for t in war2_traces if t["role"] == "trader"} == set(BOT_ACCOUNTS)
    assert len([t for t in war2_traces if t["role"] == "trader"]) == len(BOT_ACCOUNTS)
    env.wait_until(
        lambda: _rows(
            room,
            "SELECT trace_id FROM market_reaction_traces WHERE role='market_maker' AND guidance_id = ?",
            (WAR2_GUIDANCE_ID,),
        ),
        timeout=25,
        description="mm:1 guided reaction trace for war2",
    )
    env.set_clock(room, EPOCH + timedelta(seconds=210))
    env.wait_until(
        lambda: _one(
            room,
            "SELECT outcome FROM world_plot_candidates WHERE candidate_id='plot:world-war:2'",
        ) == {"outcome": "SUCCESS"},
        timeout=15,
        description="war2 candidate SUCCESS",
    )
    assert _one(room, "SELECT status FROM world_plot_instances WHERE instance_id='world-war#2'") == {
        "status": "OCCURRED"
    }
    with in_room(room):
        from ifrontier.services import world_plot

        evaluations = {
            c["candidate_id"]: c
            for c in world_plot.evaluate_candidates(now=EPOCH + timedelta(seconds=210))
        }
    war2_eval = evaluations["plot:world-war:2"]
    assert war2_eval["candidate_outcome"] == "SUCCESS"
    assert war2_eval["instance"]["aftermath_of"] == "world-war#1"
    assert war2_eval["instance"]["aftermath"]["occurred_fact_state"] == "PUBLISHED"
    candidate2 = _one(
        room,
        "SELECT card_id, premises_json FROM world_plot_candidates WHERE candidate_id='plot:world-war:2'",
    )
    assert candidate2["card_id"] == war2_card_id
    assert [p["fact_key"] for p in json.loads(candidate2["premises_json"])] == [
        "world:war:1:began",
        "world:war:2:began",
    ]

    # Recorded economics/history: two occurrences, no duplicate facts/news/orders.
    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records") == 2
    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_publications") == 2
    assert _count(room, "SELECT COUNT(*) AS n FROM events WHERE event_type='world.action.executed'") == 2
    assert _one(room, "SELECT COUNT(*) AS n FROM news WHERE text = ? AND variant_id IS NOT NULL", (WAR1_TEXT,)) == {"n": 1}
    assert _one(room, "SELECT COUNT(*) AS n FROM news WHERE text = ? AND variant_id IS NOT NULL", (WAR2_TEXT,)) == {"n": 1}
    assert _count(room, "SELECT COUNT(*) AS n FROM market_reaction_traces WHERE variant_id = ?", (war1_variant,)) == war1_trace_total
    assert _count(room, "SELECT COUNT(*) AS n FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (war1_card_id,)) == 1
    # Alice spent 12,600 on four authorizations and received 2,500 resale.
    with in_room(room):
        alice_cash = query(room, "SELECT cash FROM accounts WHERE account_id='user:alice'")[0]["cash"]
        bob_cash = query(room, "SELECT cash FROM accounts WHERE account_id='user:bob'")[0]["cash"]
    assert float(alice_cash) == pytest.approx(ALICE_CASH - TOTAL_AUTH_SPEND + RESALE_PRICE)
    assert float(bob_cash) == pytest.approx(BOB_CASH - RESALE_PRICE)
    assert _one(room, "SELECT COUNT(*) AS n FROM news_inventory_instances WHERE owner_id='user:alice' AND status='CONSUMED'") == {"n": 2}
    assert _one(room, "SELECT COUNT(*) AS n FROM news_inventory_instances WHERE owner_id='user:alice' AND status='DESTROYED'") == {"n": 1}
    assert _one(room, "SELECT COUNT(*) AS n FROM news_inventory_instances WHERE owner_id='user:bob' AND status='ACTIVE'") == {"n": 1}


def test_publication_broadcast_failure_keeps_fact_and_retry_is_idempotent(
    formal_room, monkeypatch
) -> None:
    """A report broadcast failure after fact commit is non-fatal and retryable.

    The world fact, plot instance, credential consumption and publication row
    commit together; only the broadcast step failed.  Retrying the publication
    later delivers the same exact variant/card once and never duplicates the
    fact, report card, consumption or bot reaction.
    """

    env: RoomTestEnv = formal_room
    setup = _setup_formal_room(env)
    room = setup["room"]
    bought = _get_catalog_and_buy(env, room)
    alpha = bought["world-war authorization alpha"]
    engine = env.engine(room)
    original_broadcast = engine.news_service.broadcast_variant
    state = {"failed": False}

    def _fail_first_broadcast(*args: Any, **kwargs: Any):
        if not state["failed"]:
            state["failed"] = True
            raise RuntimeError("injected report broadcast failure")
        return original_broadcast(*args, **kwargs)

    monkeypatch.setattr(engine.news_service, "broadcast_variant", _fail_first_broadcast)
    env.set_clock(room, EPOCH + timedelta(seconds=50))
    consumed = _consume(
        env,
        room,
        alpha["instance_id"],
        key="fail-publication-broadcast-consume",
        expect=200,
    ).json()
    effect = consumed["world_effect"]
    assert effect["status"] == "EXECUTED" and effect["simulated"] is False
    assert effect["occurred_fact_key"] == "world:war:1:began"
    assert effect["publication"]["status"] == "BROADCAST_FAILED"
    assert effect["publication"]["error"]
    report_variant = effect["publication"]["variant_id"]
    report_card = effect["publication"]["card_id"]

    # Fact/credential/publication/card/version all survived the notification
    # failure; only the broadcast event is missing.
    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records WHERE fact_key='world:war:1:began' AND status='OCCURRED'") == 1
    assert _one(room, "SELECT status FROM rights WHERE credential_id = ?", (alpha["credential_id"],)) == {"status": "USED"}
    assert _one(room, "SELECT status FROM news_inventory_instances WHERE instance_id = ?", (alpha["instance_id"],)) == {"status": "CONSUMED"}
    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_publications WHERE fact_key='world:war:1:began'") == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (report_card,)) == 1
    assert _broadcast_count(room, report_variant) == 0
    assert _count(room, "SELECT COUNT(*) AS n FROM events WHERE event_type='world.action.executed'") == 1
    assert _traces_for_variant(room, report_variant) == []
    assert _count(room, "SELECT COUNT(*) AS n FROM orders WHERE account_id LIKE 'bot:%'") == 0

    # Retrying the publication delivers the exact stored variant/broadcast
    # once; the fact, report card, allocation and credential do not duplicate.
    action = _world_war_action(card_local=WAR1_CARD_LOCAL, war_index=1)
    pub = action["publication"]
    with in_room(room):
        retried = world_publication.publish_fact(
            "world:war:1:began",
            summary=pub["summary"],
            kind=pub["kind"],
            symbols=pub["symbols"],
            tags=pub["tags"],
            public_attributes=pub["public_attributes"],
            approved_by="host:world-intervention",
            news_service=engine.news_service,
            event_store=engine.event_store,
            now=EPOCH + timedelta(seconds=50),
            disclosed_at=EPOCH + timedelta(seconds=50),
            actor_id="system",
        )
    assert retried.status == "PUBLISHED", retried.error
    assert retried.idempotent is True
    assert retried.card_id == report_card and retried.variant_id == report_variant
    assert _broadcast_count(room, report_variant) == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (report_card,)) == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records") == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_publications") == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM events WHERE event_type='world.action.executed'") == 1
    assert _one(room, "SELECT status FROM rights WHERE credential_id = ?", (alpha["credential_id"],)) == {"status": "USED"}
    assert _traces_for_variant(room, report_variant) == []
    assert _count(room, "SELECT COUNT(*) AS n FROM orders WHERE account_id LIKE 'bot:%'") == 0


def test_bot_reaction_failure_keeps_fact_card_and_restart_is_idempotent(
    formal_room, monkeypatch
) -> None:
    """A bot reaction failure after card publish does not undo world history."""

    env: RoomTestEnv = formal_room
    setup = _setup_formal_room(env)
    room = setup["room"]
    war1_card_id = setup["war1_card_id"]
    bought = _get_catalog_and_buy(env, room)
    alpha = bought["world-war authorization alpha"]
    env.set_clock(room, EPOCH + timedelta(seconds=50))
    consumed = _consume(
        env, room, alpha["instance_id"], key="reaction-failure-consume", expect=200
    ).json()
    assert consumed["world_effect"]["publication"]["status"] == "PUBLISHED"

    engine = env.engine(room)
    news_engine = engine.news_tick_engine
    news_runner = news_engine._commonbot_emergency_runner
    original_maybe_react = news_runner.maybe_react

    def _fail_reaction(*args: Any, **kwargs: Any):
        raise RuntimeError("injected bot reaction failure")

    monkeypatch.setattr(news_runner, "maybe_react", _fail_reaction)
    env.set_clock(room, EPOCH + timedelta(seconds=60))
    env.wait_until(
        lambda: _one(
            room,
            "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL",
            (war1_card_id,),
        ),
        timeout=25,
        description="war1 card published despite bot reaction failure",
    )
    env.wait_until(
        lambda: _one(
            room,
            "SELECT status FROM news_delivery_steps WHERE plan_id = 'plan:formal-war-1'",
        )
        == {"status": "DELIVERED"},
        timeout=25,
        description="war1 delivery step delivered",
    )
    war1_variant = _one(
        room,
        "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL",
        (war1_card_id,),
    )["variant_id"]
    step = _one(
        room,
        "SELECT status FROM news_delivery_steps WHERE plan_id = 'plan:formal-war-1'",
    )
    assert step["status"] == "DELIVERED"
    assert _broadcast_count(room, war1_variant) == 1
    assert _count(
        room,
        "SELECT COUNT(*) AS n FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'bot:inst:1'",
        (war1_variant,),
    ) == 1
    assert [t for t in _traces_for_variant(room, war1_variant) if t["role"] == "trader"] == []
    assert _count(room, "SELECT COUNT(*) AS n FROM orders WHERE account_id LIKE 'bot:%'") == 0
    assert _count(room, "SELECT COUNT(*) AS n FROM market_trades WHERE symbol = ? AND quantity > 0", (SYMBOL,)) == 0
    # The fact, credential, card and broadcast remain committed/published.
    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records WHERE fact_key='world:war:1:began' AND status='OCCURRED'") == 1
    assert _one(room, "SELECT status FROM rights WHERE credential_id = ?", (alpha["credential_id"],)) == {"status": "USED"}
    assert _one(room, "SELECT status FROM news_inventory_instances WHERE instance_id = ?", (alpha["instance_id"],)) == {"status": "CONSUMED"}
    assert _count(room, "SELECT COUNT(*) AS n FROM events WHERE event_type='world.action.executed'") == 1
    assert _one(room, "SELECT scenario_outcome FROM news WHERE card_id = ? AND variant_id IS NULL", (war1_card_id,)) == {"scenario_outcome": "SUCCESS"}
    assert _count(room, "SELECT COUNT(*) AS n FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (war1_card_id,)) == 1

    # Restart + a later scheduler pass must not replay the broadcast, card,
    # world action, credentials or orders.
    monkeypatch.setattr(news_runner, "maybe_react", original_maybe_react)
    env.restart_server(rooms=[room])
    env.attach_presence(room)
    env.assert_production_schedulers_running(room)
    env.set_clock(room, EPOCH + timedelta(seconds=66))
    env.wait_until(
        lambda: _count(
            room,
            "SELECT COUNT(*) AS n FROM orders WHERE account_id = 'mm:1' "
            "AND symbol = ? AND status IN ('OPEN','PARTIAL_FILLED')",
            (SYMBOL,),
        )
        >= 2,
        timeout=25,
        description="mm:1 baseline after restart following reaction failure",
    )
    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records") == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_publications WHERE fact_key='world:war:1:began'") == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM events WHERE event_type='world.action.executed'") == 1
    assert _broadcast_count(room, war1_variant) == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (war1_card_id,)) == 1
    assert [t for t in _traces_for_variant(room, war1_variant) if t["role"] == "trader"] == []
    assert _count(room, "SELECT COUNT(*) AS n FROM orders WHERE account_id LIKE 'bot:%'") == 0
    assert _count(room, "SELECT COUNT(*) AS n FROM market_trades WHERE symbol = ? AND quantity > 0", (SYMBOL,)) == 0


def test_reaction_failed_publication_is_nonfatal_and_retryable(
    formal_room, monkeypatch
) -> None:
    """REACTION_FAILED after fact commit keeps fact/credential/publication and retries once."""
    env: RoomTestEnv = formal_room
    setup = _setup_formal_room(env)
    room = setup["room"]
    delta = _get_catalog_and_buy(env, room)["world-war authorization delta"]
    engine = env.engine(room)

    def _failing_reactor(event: Any):
        raise RuntimeError("injected publication reactor failure")

    monkeypatch.setattr(
        engine,
        "world_intervention_hook",
        build_world_hook(
            news_service=engine.news_service,
            event_store=engine.event_store,
            reactor=_failing_reactor,
        ),
    )
    env.set_clock(room, EPOCH + timedelta(seconds=50))
    consumed = _consume(
        env, room, delta["instance_id"], key="reaction-failed-consume", expect=200
    ).json()
    effect = consumed["world_effect"]
    assert effect["status"] == "EXECUTED" and effect["simulated"] is False
    assert effect["occurred_fact_key"] == "world:reserve-war:1:began"
    assert effect["plot_instance_id"] == "world-war-reserve#1"
    assert effect["scenario_card_id"] in (None, "")
    assert effect["publication"]["status"] == "REACTION_FAILED"
    assert "injected publication reactor failure" in str(effect["publication"]["error"])
    report_variant = effect["publication"]["variant_id"]
    report_card = effect["publication"]["card_id"]

    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records WHERE fact_key='world:reserve-war:1:began' AND status='OCCURRED'") == 1
    assert _one(room, "SELECT status FROM rights WHERE credential_id = ?", (delta["credential_id"],)) == {"status": "USED"}
    assert _one(room, "SELECT status FROM news_inventory_instances WHERE instance_id = ?", (delta["instance_id"],)) == {"status": "CONSUMED"}
    assert _one(room, "SELECT status FROM world_plot_instances WHERE instance_id='world-war-reserve#1'") == {"status": "OCCURRED"}
    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_publications WHERE fact_key='world:reserve-war:1:began'") == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (report_card,)) == 1
    assert _broadcast_count(room, report_variant) == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM events WHERE event_type='world.action.executed'") == 1
    assert _event_count(room, "world.fact.reacted") == 0
    assert _traces_for_variant(room, report_variant) == []
    assert _count(room, "SELECT COUNT(*) AS n FROM orders WHERE account_id LIKE 'bot:%'") == 0
    pub = _spare_action()["publication"]
    retry_kwargs = dict(
        summary=pub["summary"],
        kind=pub["kind"],
        symbols=pub["symbols"],
        tags=pub["tags"],
        public_attributes=pub.get("public_attributes"),
        approved_by="host:world-intervention",
        news_service=engine.news_service,
        event_store=engine.event_store,
        now=EPOCH + timedelta(seconds=50),
        disclosed_at=EPOCH + timedelta(seconds=50),
        actor_id="system",
    )
    with in_room(room):
        retried = world_publication.publish_fact(
            "world:reserve-war:1:began",
            reactor=lambda event: [],
            **retry_kwargs,
        )
    assert retried.status == "PUBLISHED", retried.error
    assert retried.idempotent is True
    assert (retried.card_id, retried.variant_id) == (report_card, report_variant)
    assert _event_count(room, "world.fact.reacted") == 1
    assert _broadcast_count(room, report_variant) == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (report_card,)) == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records WHERE fact_key='world:reserve-war:1:began'") == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM events WHERE event_type='world.action.executed'") == 1
    assert _one(room, "SELECT status FROM rights WHERE credential_id = ?", (delta["credential_id"],)) == {"status": "USED"}
    assert _count(room, "SELECT COUNT(*) AS n FROM orders WHERE account_id LIKE 'bot:%'") == 0
    with in_room(room):
        again = world_publication.publish_fact(
            "world:reserve-war:1:began",
            reactor=lambda event: [],
            **retry_kwargs,
        )
    assert again.status == "ALREADY_PUBLISHED"
    assert _event_count(room, "world.fact.reacted") == 1
    assert _broadcast_count(room, report_variant) == 1
    assert _count(room, "SELECT COUNT(*) AS n FROM world_fact_records WHERE fact_key='world:reserve-war:1:began'") == 1
