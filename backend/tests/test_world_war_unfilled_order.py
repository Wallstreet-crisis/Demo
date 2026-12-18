"""P1 composite acceptance: world war launched, player's order stays unfilled.

One end-to-end room (Studio-style world package -> frozen room snapshot ->
trusted world-action execution -> scenario tick + guidance -> real bots /
market maker -> real matching) tells the whole story:

1. Alice buys four independent world-war launch authorizations from the
   configured black-market shelf (snapshot store items with
   ``chain_defaults.rights`` + ``chain_defaults.world_action``).
2. Alice resells one authorization to Bob (atomic cash/ownership/credential
   transfer); Alice destroys another through the real destroy flow and gets a
   real holder-visible DESTROY receipt, then publishes a player-authored public
   notice quoting that receipt (the mechanism's destroy receipt is holder-only;
   see "Destroy visibility" below).
3. Alice has existing AAA holdings and places a resting SELL limit order above
   the market.  Short selling is not supported: the ledger rejects negative
   positions, so a crossing 350-share SELL against her 300-share position raises
   ``insufficient position for seller`` and leaves no order/trade/negative
   position (a temporary deep bid lets the order walk past the first MM fill
   and prove the whole order rolls back).  Her 300-share limit sell is the
   bearish expression available to her, and it remains OPEN/unfilled even
   though the war occurs.
4. Alice consumes a valid authorization: the real ``world_intervention``
   executor records an OCCURRED world fact, a real plot instance/candidate and
   an approved world publication inside the credential transaction.  On the
   authored scenario tick the war news card (``world_v1`` on that fact) is
   published; its ``success_criteria.system_guidance`` drives a real retail
   chase seller (AAA), a real contrarian buyer (BBB) and the real market maker
   (wider AAA/BBB spread, smaller size) through the real matching engine.
5. A second valid authorization is consumed: the second war gets its own fact,
   plot instance ``world-war#2`` with ``aftermath_of == world-war#1`` and
   premises on the first war's fact; the second authored notice publishes and
   history/aftermath stays consistent.  Alice's limit sell is still unfilled.
6. Receipts, world facts, publications, plot instances, news/deliveries,
   guidance issuances, reaction traces, orders, trades, positions and P&L are
   all recorded and asserted.  No LLM/network call is made; no price, fill or
   post-setup account state is written by the test -- every fill comes from
   ``submit_limit_order``/matching, and all initial cash/positions are fixture
   setup only.

Shorting boundary: ``apply_trade_executed`` refuses a seller quantity beyond
the seller's current position, and there is no borrow/margin primitive.  A
bearish player can therefore only sell existing holdings (and later repurchase);
they cannot short.  The composite intentionally uses that boundary: Alice's
resting limit sell cannot be filled while the war turns the market into
sellers, so she keeps her holdings and her war-related authorization costs.

Destroy visibility: the inventory destroy receipt is holder-only
(``get_receipt``); the product exposes no system-issued public destroy receipt.
The test records the real receipt, verifies non-party access is denied, and
publishes a player-authored broadcast notice quoting the real receipt id.  That
notice is a player claim (copying it grants nothing), while the receipt itself
is verifiable by the holder.

The two wars are separate occurrences in the same room: ``world-war#1`` is
consumed at t=50 and published at t=60; ``world-war#2`` is consumed at t=150
and published at t=200.  ``world-war#2`` lists ``world-war#1`` as its aftermath
and its card premises include the first war's fact.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional
from uuid import uuid4

import pytest

from market_reaction_support import (
    WorldEnv,
    card,
    cohort,
    guidance_remaining,
    in_room,
    latest_trace,
    list_issuances,
    make_account,
    make_engine,
    make_runner,
    orders_for,
    package,
    prepare_room,
    public_observation,
    query,
    run_tick,
    setup_market,
    t,
    trades_for,
    variant_for_card,
)
from world_template_support import world_env  # noqa: F401  (pytest fixture)

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.infra.sqlite.market import get_last_price
from ifrontier.infra.sqlite.orders import cancel_orders_by_account
from ifrontier.services import market_maker as market_maker_module
from ifrontier.services import market_reaction_trace as trace_service
from ifrontier.services import world_intervention, world_plot, world_template_common
from ifrontier.services.news import NewsService
from ifrontier.services.news_inventory import NewsInventoryService
from ifrontier.services.news_market import MarketError, NewsMarketService
from ifrontier.services.market_maker import MarketMaker, MarketMakerConfig
from ifrontier.services.matching import submit_limit_order


WAR1_TEXT = "世界大战爆发：AAA 与 BBB 供应链中断，市场进入紧急状态。"
WAR2_TEXT = "第二场世界大战爆发：AAA 与 BBB 再次陷入停摆。"
DESTROY_NOTICE_TEMPLATE = (
    "公开销毁回执：{receipt_id}。该世界大战启动权凭证已作废；"
    "复制回执或正文不产生任何干预权。"
)

WAR_RIGHTS = {
    "hold": True,
    "resale": True,
    "cite": True,
    "verify": True,
    "disclose": True,
    "intervene": True,
    "intervention_kind": "WORLD_WAR_LAUNCH",
}

ALICE_INITIAL_CASH = 1_000_000.0
ALICE_INITIAL_AAA = 300.0
ALICE_SELL_PRICE = 10.20
BOB_INITIAL_CASH = 500_000.0
RET_CASH = 100_000.0
RET_AAA = 200.0
RET_BBB = 100.0
RET_A = "bot:ww-ret-a"
RET_B = "bot:ww-ret-b"
MM_CASH = 1_000_000.0
MM_AAA = 10_000.0
MM_BBB = 1_000.0
MM_CCC = 500.0
LIQ_CASH = 50_000.0
LIQ_AAA = 200.0
LIQBUY_CASH = 100_000.0
LIQ2_CASH = 50_000.0
LIQ2_BBB = 40.0
BASELINE_CAPITAL = 1_000_000.0
RESALE_PRICE = 2_500.0
WAR1_PRICE = 3_000.0
WAR2_PRICE = 3_200.0
SOLD_PRICE = 3_100.0
DESTROYED_PRICE = 3_300.0
TOTAL_AUTHORIZATION_SPEND = WAR1_PRICE + WAR2_PRICE + SOLD_PRICE + DESTROYED_PRICE

ACCOUNTS = (
    "user:alice",
    "user:bob",
    "user:liquidity",
    "user:liqbuyer",
    "user:liquidity2",
    RET_A,
    RET_B,
    "mm:test",
)

INITIAL_CASH = {
    "user:alice": ALICE_INITIAL_CASH,
    "user:bob": BOB_INITIAL_CASH,
    "user:liquidity": LIQ_CASH,
    "user:liqbuyer": LIQBUY_CASH,
    "user:liquidity2": LIQ2_CASH,
    RET_A: RET_CASH,
    RET_B: RET_CASH,
    "mm:test": MM_CASH,
}
INITIAL_POSITIONS = {
    "user:alice": {"AAA": ALICE_INITIAL_AAA},
    "user:liquidity": {"AAA": LIQ_AAA},
    "user:liquidity2": {"BBB": LIQ2_BBB},
    RET_A: {"AAA": RET_AAA, "BBB": RET_BBB},
    RET_B: {"AAA": RET_AAA, "BBB": RET_BBB},
    "mm:test": {"AAA": MM_AAA, "BBB": MM_BBB, "CCC": MM_CCC},
}


@pytest.fixture(autouse=True)
def _no_model_calls(monkeypatch) -> List[Dict[str, Any]]:
    """Cheap deterministic reactions only: any LLM call is a test failure."""
    calls: List[Dict[str, Any]] = []

    def _forbidden(**kwargs: Any):
        calls.append(dict(kwargs))
        raise AssertionError("LLM must not be called by the composite reactions")

    monkeypatch.setattr("ifrontier.services.commonbot._llm_decide_from_news", _forbidden)
    yield calls
    assert calls == []


# ---------------------------------------------------------------------------
# Local helpers
# ---------------------------------------------------------------------------


def _world_war_action(**overrides: Any) -> Dict[str, Any]:
    action: Dict[str, Any] = {
        "version": 1,
        "kind": "WORLD_WAR_LAUNCH",
        "template_key": "world-war",
        "participants": ["polity:north", "polity:south"],
        "fact_prefix": "world:war",
        "subject": "world:war",
        "scope": ["world:war", "company:AAA", "company:BBB"],
        "attributes": {"severity": "global"},
        "aftermath_of": "auto",
        "publication": {
            "summary": "A world war has begun; global supply chains are disrupted.",
            "kind": "WORLD_EVENT",
            "symbols": ["AAA", "BBB"],
            "tags": ["world_war", "world_fact_report"],
            "public_attributes": {"severity": "global"},
        },
    }
    action.update(overrides)
    return action


def _war_store_item(description: str, action: Dict[str, Any], *, price: float) -> Dict[str, Any]:
    """Server-authored room store item: snapshot -> offer content (trusted)."""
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


def _war_card(
    local_id: str,
    *,
    text: str,
    fact_keys: Iterable[str],
    schedule_offset: int,
    guidance: Optional[Dict[str, Any]] = None,
    delivery_plan: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    c = card(
        local_id,
        kind="WORLD_EVENT",
        text=text,
        symbols=["AAA", "BBB"],
        tags=["scenario", "world_war"],
        guidance=guidance,
        delivery_plan=delivery_plan,
        schedule_offset=schedule_offset,
    )
    keys = list(fact_keys)
    specs = [{"fact_key": key, "status": ["OCCURRED"]} for key in keys]
    c["success_criteria"]["world_v1"] = {
        "world_fact": specs[0] if len(specs) == 1 else specs
    }
    return c


def _broadcast_plan(plan_id: str) -> Dict[str, Any]:
    return {
        "plan_id": plan_id,
        "story_key": plan_id,
        "steps": [
            {
                "step_id": "public-announce",
                "version": "success",
                "channel": "broadcast",
                "delay_seconds": 0,
                "effective_delay_seconds": 0,
            }
        ],
    }


def _war1_guidance() -> Dict[str, Any]:
    return {
        "id": "world-war-1-guidance",
        "targets": [
            {
                "role": "market_maker",
                "decision": "widen_spread",
                "symbols": ["AAA", "BBB"],
                "spread_multiplier": 3.0,
                "size_multiplier": 0.4,
                "rounds": 2,
                "ttl_seconds": 900,
                "audience": "public",
                "note": "系统世界大战公告：做市商扩大 AAA/BBB 价差并缩量两轮",
            },
            {
                "role": "retail",
                "decision": "chase",
                "symbols": ["AAA"],
                "size_multiplier": 2.0,
                "ttl_seconds": 900,
                "audience": "public",
                "account_id": RET_A,
                "note": "散户追跌：在战争利空下加倍卖出 AAA",
            },
            {
                "role": "retail",
                "decision": "contrarian",
                "symbols": ["BBB"],
                "size_multiplier": 1.2,
                "ttl_seconds": 900,
                "audience": "public",
                "account_id": RET_B,
                "note": "反向判断者：在相同的战争利空下买入 BBB",
            },
        ],
    }


def _war2_guidance() -> Dict[str, Any]:
    return {
        "id": "world-war-2-guidance",
        "targets": [
            {
                "role": "retail",
                "decision": "chase",
                "symbols": ["AAA"],
                "size_multiplier": 1.5,
                "ttl_seconds": 900,
                "audience": "public",
                "account_id": RET_A,
                "note": "第二场战争：散户再次追跌卖出 AAA",
            },
            {
                "role": "retail",
                "decision": "contrarian",
                "symbols": ["BBB"],
                "size_multiplier": 1.0,
                "ttl_seconds": 900,
                "audience": "public",
                "account_id": RET_B,
                "note": "第二场战争：反向判断者再次买入 BBB",
            },
        ],
    }


def _rows(room: str, sql: str, params: Iterable[Any] = ()) -> List[Dict[str, Any]]:
    return query(room, sql, params)


def _one(room: str, sql: str, params: Iterable[Any] = ()) -> Optional[Dict[str, Any]]:
    rows = query(room, sql, params)
    return rows[0] if rows else None


def _feed_texts(room: str) -> List[str]:
    return [
        str(row["text"])
        for row in _rows(
            room,
            "SELECT text FROM news WHERE variant_id IS NOT NULL ORDER BY rowid ASC",
        )
    ]


def _last_prices(room: str) -> Dict[str, float]:
    with in_room(room):
        return {
            symbol: float(get_last_price(symbol) or 0.0)
            for symbol in ("AAA", "BBB", "CCC")
        }


def _snapshot(room: str, account_id: str) -> Dict[str, Any]:
    with in_room(room):
        snap = get_snapshot(account_id)
    return {
        "cash": float(snap.cash),
        "positions": {str(k): float(v) for k, v in (snap.positions or {}).items()},
    }


def _equity(snapshot: Dict[str, Any], prices: Dict[str, float]) -> float:
    return float(snapshot["cash"]) + sum(
        qty * float(prices.get(symbol, 0.0))
        for symbol, qty in snapshot["positions"].items()
    )


def _order_by_id(room: str, order_id: str) -> Optional[Dict[str, Any]]:
    return _one(
        room,
        "SELECT order_id, account_id, symbol, side, order_type, price, "
        "quantity_remaining, status FROM orders WHERE order_id = ?",
        (order_id,),
    )


# ---------------------------------------------------------------------------
# The composite scenario
# ---------------------------------------------------------------------------


def test_world_war_launched_player_limit_order_stays_unfilled(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The market maker's health/capital base is a fixture knob (as in the
    # guidance tests): it only scales MM capital, never a fill price.
    monkeypatch.setattr(market_maker_module, "BASELINE_CAPITAL", BASELINE_CAPITAL)

    # ------------------------------------------------------------------
    # 0. Author the world package and pin it as a frozen room snapshot.
    # ------------------------------------------------------------------
    room = f"world-war-unfilled-{uuid4().hex[:8]}"
    war1_card_id = world_template_common.card_instance_id(room, "war1_notice")
    war2_card_id = world_template_common.card_instance_id(room, "war2_notice")

    war1_action = _world_war_action(
        participants=["polity:north", "polity:south"],
        attributes={"severity": "global", "war_index": 1},
        card_id=war1_card_id,
        candidate_id="plot:world-war:1",
        premises=[{"type": "fact_occurred", "fact_key": "world:war:1:began"}],
        publication={
            "summary": "First world war has begun: AAA/BBB supply chains are disrupted.",
            "kind": "WORLD_EVENT",
            "symbols": ["AAA", "BBB"],
            "tags": ["world_war", "world_fact_report"],
            "public_attributes": {"severity": "global", "war_index": 1},
        },
    )
    war2_action = _world_war_action(
        participants=["polity:east", "polity:west"],
        attributes={"severity": "global", "war_index": 2},
        aftermath_of="world-war#1",
        card_id=war2_card_id,
        candidate_id="plot:world-war:2",
        premises=[
            {"type": "fact_occurred", "fact_key": "world:war:1:began"},
            {"type": "fact_occurred", "fact_key": "world:war:2:began"},
        ],
        publication={
            "summary": "Second world war has begun: AAA/BBB supply chains halt again.",
            "kind": "WORLD_EVENT",
            "symbols": ["AAA", "BBB"],
            "tags": ["world_war", "world_fact_report"],
            "public_attributes": {"severity": "global", "war_index": 2},
        },
    )
    spare_action = _world_war_action(
        participants=["polity:spare"],
        attributes={"severity": "reserve"},
        publication={
            "summary": "A reserve world war has begun.",
            "kind": "WORLD_EVENT",
            "symbols": ["AAA", "BBB"],
            "tags": ["world_war", "world_fact_report"],
        },
    )

    pkg = package(
        [
            _war_card(
                "war1_notice",
                text=WAR1_TEXT,
                fact_keys=["world:war:1:began"],
                schedule_offset=60,
                guidance=_war1_guidance(),
                delivery_plan=_broadcast_plan("plan:world-war-1"),
            ),
            _war_card(
                "war2_notice",
                text=WAR2_TEXT,
                fact_keys=["world:war:1:began", "world:war:2:began"],
                schedule_offset=200,
                guidance=_war2_guidance(),
                delivery_plan=_broadcast_plan("plan:world-war-2"),
            ),
        ]
    )
    pkg["news_store_items"] = [
        _war_store_item("world-war authorization alpha", war1_action, price=WAR1_PRICE),
        _war_store_item("world-war authorization beta", war2_action, price=WAR2_PRICE),
        _war_store_item("world-war authorization gamma", spare_action, price=SOLD_PRICE),
        _war_store_item("world-war authorization delta", spare_action, price=DESTROYED_PRICE),
    ]

    room, card_map = prepare_room(world_env, pkg, room_id=room, label="world-war-unfilled")
    assert card_map == {"war1_notice": war1_card_id, "war2_notice": war2_card_id}
    setup_market(room)

    # Initial accounts/positions are fixture setup only.  All later state
    # changes come from real services, matching and ledger settlement.
    make_account(room, "user:alice", cash=ALICE_INITIAL_CASH, positions={"AAA": ALICE_INITIAL_AAA}, news_user=True)
    make_account(room, "user:bob", cash=BOB_INITIAL_CASH, news_user=True)
    make_account(room, "user:liquidity", cash=LIQ_CASH, positions={"AAA": LIQ_AAA})
    make_account(room, "user:liqbuyer", cash=LIQBUY_CASH)
    make_account(room, "user:liquidity2", cash=LIQ2_CASH, positions={"BBB": LIQ2_BBB})
    make_account(room, RET_A, cash=RET_CASH, positions={"AAA": RET_AAA, "BBB": RET_BBB}, owner_type="bot", news_user=True)
    make_account(room, RET_B, cash=RET_CASH, positions={"AAA": RET_AAA, "BBB": RET_BBB}, owner_type="bot", news_user=True)
    make_account(room, "mm:test", cash=MM_CASH, positions={"AAA": MM_AAA, "BBB": MM_BBB, "CCC": MM_CCC}, owner_type="market_maker")

    store = SqliteEventStore()
    news = NewsService(store)
    market = NewsMarketService(news, event_store=store)
    inventory = NewsInventoryService(news, event_store=store)

    # ------------------------------------------------------------------
    # 1. Catalog + buy four independent authorizations from server content.
    # ------------------------------------------------------------------
    from ifrontier.app import api as api_module

    with in_room(room):
        source, config_items, scenario_id = api_module._resolve_active_news_store_items()
        assert source == "snapshot"
        catalog = market.list_catalog(
            "user:alice",
            source=source,
            config_items=config_items,
            scenario_id=scenario_id,
            now=t(20),
        )
    offers = {item["description"]: item for item in catalog["items"]}
    assert set(offers) == {
        "world-war authorization alpha",
        "world-war authorization beta",
        "world-war authorization gamma",
        "world-war authorization delta",
    }
    for item in offers.values():
        assert item["rights"]["intervene"] is True
        assert item["rights"]["intervention_kind"] == "WORLD_WAR_LAUNCH"
        assert item["effects"]["intervention"]["kind"] == "WORLD_WAR_LAUNCH"
        assert "world_action" not in item  # trusted config is not exposed on the quote
    # Trusted config travelled from the scenario snapshot into offer content.
    for desc, expected_card in (
        ("world-war authorization alpha", war1_card_id),
        ("world-war authorization beta", war2_card_id),
    ):
        offer_row = _one(
            room,
            "SELECT * FROM news_market_offers WHERE offer_id = ?",
            (offers[desc]["offer_id"],),
        )
        assert offer_row is not None
        content = json.loads(offer_row["content_json"])
        trusted = content["chain_defaults"]["world_action"]
        assert trusted["card_id"] == expected_card
        assert content["chain_defaults"]["rights"]["intervention_kind"] == "WORLD_WAR_LAUNCH"

    purchases = {}
    for desc, offer in offers.items():
        with in_room(room):
            purchases[desc] = market.purchase(
                actor="user:alice",
                offer_id=offer["offer_id"],
                request_key=f"buy-{desc}",
                now=t(20),
            )
    war1 = purchases["world-war authorization alpha"]
    war2 = purchases["world-war authorization beta"]
    sold = purchases["world-war authorization gamma"]
    destroyed = purchases["world-war authorization delta"]
    assert len({p["instance_id"] for p in purchases.values()}) == 4
    assert len({p["credential_id"] for p in purchases.values()}) == 4
    assert all(p["status"] == "ACTIVE" for p in purchases.values())
    assert all(p["rights"]["intervene"] for p in purchases.values())
    for p in purchases.values():
        assert _one(
            room,
            "SELECT credential_id FROM rights WHERE credential_id = ? AND kind = 'WORLD_INTERVENTION' AND holder_id = 'user:alice' AND status = 'ACTIVE'",
            (p["credential_id"],),
        )
    alice_after_purchase = _snapshot(room, "user:alice")
    assert alice_after_purchase["cash"] == pytest.approx(ALICE_INITIAL_CASH - TOTAL_AUTHORIZATION_SPEND)

    # ------------------------------------------------------------------
    # 2. Resale of one authorization to Bob (cash + ownership + right move).
    # ------------------------------------------------------------------
    with in_room(room):
        transfer = inventory.transfer(
            "user:alice",
            sold["instance_id"],
            "user:bob",
            price_cash=RESALE_PRICE,
            request_key="resale-war-gamma",
            now=t(25),
        )
    assert transfer["from_user_id"] == "user:alice"
    assert transfer["to_user_id"] == "user:bob"
    assert transfer["price_cash"] == pytest.approx(RESALE_PRICE)
    assert transfer["receipt_id"]
    assert _one(
        room,
        "SELECT event_type FROM news_inventory_events WHERE instance_id = ? ORDER BY rowid DESC LIMIT 1",
        (sold["instance_id"],),
    ) == {"event_type": "TRANSFERRED"}
    alice_after_resale = _snapshot(room, "user:alice")
    bob_after_resale = _snapshot(room, "user:bob")
    assert alice_after_resale["cash"] == pytest.approx(
        ALICE_INITIAL_CASH - TOTAL_AUTHORIZATION_SPEND + RESALE_PRICE
    )
    assert bob_after_resale["cash"] == pytest.approx(BOB_INITIAL_CASH - RESALE_PRICE)
    # Resale is an internal cash transfer: no cash is created.
    assert (
        alice_after_resale["cash"] + bob_after_resale["cash"]
        == pytest.approx(ALICE_INITIAL_CASH - TOTAL_AUTHORIZATION_SPEND + BOB_INITIAL_CASH)
    )
    with in_room(room):
        alice_view = inventory.get_instance("user:alice", sold["instance_id"])
        bob_view = inventory.get_instance("user:bob", sold["instance_id"])
    assert alice_view["owned"] is False and alice_view["history_only"] is True
    assert alice_view["read_history_preserved"] is True
    assert bob_view["owned"] is True and bob_view["action"]["available"] is True
    assert _one(
        room,
        "SELECT holder_id, status FROM rights WHERE credential_id = ?",
        (sold["credential_id"],),
    ) == {"holder_id": "user:bob", "status": "ACTIVE"}
    with in_room(room):
        with pytest.raises(MarketError) as excinfo:
            inventory.consume_intervention("user:alice", sold["instance_id"], action="WORLD_WAR_LAUNCH")
    assert "INSTANCE_NOT_FOUND" in str(excinfo.value)
    # Bob still holds a valid, unused authorization after the transfer.
    assert _one(
        room,
        "SELECT status FROM news_inventory_instances WHERE instance_id = ?",
        (sold["instance_id"],),
    ) == {"status": "ACTIVE"}

    # ------------------------------------------------------------------
    # 3. Destroy one authorization: real holder-visible receipt.
    # ------------------------------------------------------------------
    with in_room(room):
        destroyed_result = inventory.destroy(
            "user:alice",
            destroyed["instance_id"],
            reason="public anti-war display",
            request_key="destroy-war-delta",
            now=t(30),
        )
    assert destroyed_result["status"] == "DESTROYED"
    assert destroyed_result["intervention_voided"] is True
    destroy_receipt_id = destroyed_result["receipt_id"]
    with in_room(room):
        receipt_view = inventory.get_receipt("user:alice", destroy_receipt_id)
    assert receipt_view["receipt_type"] == "DESTROY"
    assert receipt_view["verified"] is True
    assert receipt_view["payload"]["intervention_voided"] is True
    assert receipt_view["payload"]["instance_id"] == destroyed["instance_id"]
    assert receipt_view["payload"]["status"] == "DESTROYED"
    assert receipt_view["payload"]["resale_allowed"] is False
    # The real credential was cancelled, and a non-party cannot read the receipt.
    assert _one(
        room,
        "SELECT status FROM rights WHERE credential_id = ?",
        (destroyed["credential_id"],),
    ) == {"status": "CANCELLED"}
    assert _one(
        room,
        "SELECT event_type FROM right_events WHERE credential_id = ? ORDER BY rowid DESC LIMIT 1",
        (destroyed["credential_id"],),
    ) == {"event_type": "CANCELLED"}
    with in_room(room):
        with pytest.raises(MarketError) as excinfo:
            inventory.get_receipt("user:bob", destroy_receipt_id)
    assert "RECEIPT_NOT_FOUND" in str(excinfo.value)
    with in_room(room):
        with pytest.raises(MarketError) as excinfo:
            inventory.consume_intervention("user:alice", destroyed["instance_id"], action="WORLD_WAR_LAUNCH")
    assert "INSTANCE_DESTROYED" in str(excinfo.value)
    assert _one(
        room,
        "SELECT event_type FROM news_inventory_events WHERE instance_id = ? ORDER BY rowid DESC LIMIT 1",
        (destroyed["instance_id"],),
    ) == {"event_type": "DESTROYED"}

    # ------------------------------------------------------------------
    # 4. Baseline market maker quotes, then Alice's resting limit sell and
    #    the short-selling boundary.
    # ------------------------------------------------------------------
    mm = MarketMaker(cfg=MarketMakerConfig(account_id="mm:test", spread_pct=0.02, min_qty=1.0))
    with in_room(room):
        baseline_matches = mm.tick_once(now=t(5), record_trace=True)
    assert baseline_matches == []
    baseline_trace = latest_trace(room, account_id="mm:test", role=trace_service.ROLE_MARKET_MAKER)
    assert baseline_trace is not None
    assert baseline_trace["judgment"]["guidance_applied"] == []
    baseline_quotes = {q["symbol"]: q for q in baseline_trace["judgment"]["quotes"]}
    assert {"AAA", "BBB"} <= set(baseline_quotes)
    base_spread_aaa = float(baseline_quotes["AAA"]["base_spread"])
    base_spread_bbb = float(baseline_quotes["BBB"]["base_spread"])
    base_qty_aaa = float(baseline_quotes["AAA"]["qty"])
    base_qty_bbb = float(baseline_quotes["BBB"]["qty"])
    assert baseline_quotes["AAA"]["guidance_issuance_ids"] == []

    # Existing holdings are the only inventory Alice can sell: she places a
    # resting SELL above the current market hoping to exit before the war.
    with in_room(room):
        alice_order_id, alice_immediate_matches = submit_limit_order(
            account_id="user:alice",
            symbol="AAA",
            side="SELL",
            price=ALICE_SELL_PRICE,
            quantity=ALICE_INITIAL_AAA,
        )
    assert alice_immediate_matches == []
    alice_order = _order_by_id(room, alice_order_id)
    assert alice_order is not None
    assert alice_order["status"] == "OPEN"
    assert alice_order["quantity_remaining"] == pytest.approx(ALICE_INITIAL_AAA)
    assert alice_order["side"] == "SELL" and alice_order["symbol"] == "AAA"

    # Short-selling boundary: Alice tries to sell 350 shares (more than her 300
    # existing holdings).  A temporary deep bid from the liquidity actor lets the
    # crossing order walk past the first 28-share MM fill; the ledger then
    # refuses the remaining sale with "insufficient position for seller" and the
    # whole order (including the first leg) rolls back -- no order, no trade,
    # no negative position.  This is the no-short-selling boundary, not a
    # hand-set fill.
    with in_room(room):
        deep_bid_id, deep_bid_matches = submit_limit_order(
            account_id="user:liqbuyer", symbol="AAA", side="BUY", price=9.00, quantity=500.0
        )
    assert deep_bid_matches == []
    with in_room(room):
        with pytest.raises(ValueError, match="insufficient position for seller"):
            submit_limit_order(
                account_id="user:alice",
                symbol="AAA",
                side="SELL",
                price=8.90,  # crosses both the baseline MM bid and the deep bid
                quantity=350.0,
            )
    with in_room(room):
        cancel_orders_by_account("user:liqbuyer")
    assert _one(room, "SELECT COUNT(*) AS n FROM orders WHERE order_id = ?", (deep_bid_id,)) == {"n": 1}
    assert _one(room, "SELECT status FROM orders WHERE order_id = ?", (deep_bid_id,)) == {"status": "CANCELLED"}
    alice_orders_after_short = orders_for(room, "user:alice")
    assert [o["order_id"] for o in alice_orders_after_short] == [alice_order_id]
    assert alice_orders_after_short[0]["quantity_remaining"] == pytest.approx(ALICE_INITIAL_AAA)
    assert _snapshot(room, "user:alice")["positions"].get("AAA", 0.0) == pytest.approx(ALICE_INITIAL_AAA)
    assert _snapshot(room, "user:liqbuyer")["positions"].get("AAA", 0.0) == pytest.approx(0.0)
    assert _one(
        room,
        "SELECT COUNT(*) AS n FROM events WHERE event_type IN ('trade.executed','EventType.TRADE_EXECUTED') "
        "AND (json_extract(payload_json, '$.buy_account_id') = 'user:alice' "
        "OR json_extract(payload_json, '$.sell_account_id') = 'user:alice')",
    ) == {"n": 0}
    assert trades_for(room, "AAA") == []
    assert trades_for(room, "BBB") == []

    # ------------------------------------------------------------------
    # 5. Consume the first authorization: real world action at t=50.
    # ------------------------------------------------------------------
    with in_room(room):
        result1 = inventory.consume_intervention(
            "user:alice",
            war1["instance_id"],
            action="WORLD_WAR_LAUNCH",
            now=t(50),
        )
    assert result1["status"] == "CONSUMED"
    assert result1["action"] == "WORLD_WAR_LAUNCH"
    assert result1["credential_id"] == war1["credential_id"]
    effect1 = result1["world_effect"]
    assert effect1["status"] == "EXECUTED"
    assert effect1["simulated"] is False
    assert effect1["executed"] is True
    assert effect1["occurred_fact_key"] == "world:war:1:began"
    assert effect1["aftermath_fact_key"] == "world:war:1:armistice"
    assert effect1["plot_instance_id"] == "world-war#1"
    assert effect1["aftermath_of"] is None
    assert effect1["candidate_id"] == "plot:world-war:1"
    assert effect1["scenario_card_id"] == war1_card_id
    assert effect1["publication"]["card_id"]
    assert effect1["effect_ref"] == f"world:WORLD_WAR_LAUNCH:{war1['instance_id']}"
    assert _one(room, "SELECT status FROM rights WHERE credential_id = ?", (war1["credential_id"],)) == {"status": "USED"}
    assert _one(room, "SELECT status FROM news_inventory_instances WHERE instance_id = ?", (war1["instance_id"],)) == {"status": "CONSUMED"}

    fact1 = _one(room, "SELECT * FROM world_fact_records WHERE fact_key = 'world:war:1:began'")
    assert fact1 is not None
    assert fact1["status"] == "OCCURRED"
    assert fact1["occurred_at"] == t(50).isoformat()
    assert fact1["source_type"] == "HOST_EVENT"
    attrs1 = json.loads(fact1["attributes_json"])
    assert attrs1["market_instance_id"] == war1["instance_id"]
    assert attrs1["market_offer_id"] == war1["offer_id"]
    assert attrs1["actor_id"] == "user:alice"
    assert attrs1["credential_id"] == war1["credential_id"]
    assert attrs1["action"] == "WORLD_WAR_LAUNCH"
    assert attrs1["war_index"] == 1
    assert attrs1["plot_instance_id"] == "world-war#1"
    assert attrs1["scenario_card_id"] == war1_card_id
    evidence1 = json.loads(fact1["evidence_json"])
    assert evidence1["offer_id"] == war1["offer_id"]
    assert evidence1["plot_instance_id"] == "world-war#1"
    instance1 = _one(
        room,
        "SELECT * FROM world_plot_instances WHERE instance_id = ?",
        ("world-war#1",),
    )
    assert instance1 is not None
    assert instance1["template_key"] == "world-war" and instance1["sequence"] == 1
    assert instance1["aftermath_of_instance_id"] is None
    assert instance1["occurred_fact_key"] == "world:war:1:began"
    assert instance1["card_id"] == war1_card_id
    assert instance1["candidate_id"] == "plot:world-war:1"
    assert instance1["status"] == "ACTIVE"  # candidate READY; fact is OCCURRED already
    assert _one(room, "SELECT outcome FROM world_plot_candidates WHERE candidate_id = 'plot:world-war:1'") == {"outcome": "READY"}
    assert len(_rows(room, "SELECT * FROM world_fact_publications WHERE fact_key = 'world:war:1:began'")) == 1
    action_events = _rows(room, "SELECT * FROM events WHERE event_type = ? ORDER BY rowid ASC", (world_intervention.WORLD_ACTION_EVENT,))
    assert len(action_events) == 1
    assert action_events[0]["occurred_at"] == t(50).isoformat()
    # The authored scenario card has NOT been published before its due tick.
    assert _one(room, "SELECT COUNT(*) AS n FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (war1_card_id,)) == {"n": 0}
    assert _one(room, "SELECT COUNT(*) AS n FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (war2_card_id,)) == {"n": 0}

    # ------------------------------------------------------------------
    # 6. T=60: first war card publishes; guidance drives real reactions.
    # ------------------------------------------------------------------
    runner = make_runner([cohort("ret_a", RET_A), cohort("ret_b", RET_B)])[2]
    _engine_store, _engine_news, engine = make_engine(runner=runner)
    run_tick(engine, room, t(60))

    war1_variant = variant_for_card(room, war1_card_id)
    war1_issuances = list_issuances(room, variant_id=war1_variant)
    assert [i["guidance_id"] for i in war1_issuances] == [
        "world-war-1-guidance",
        "world-war-1-guidance",
        "world-war-1-guidance",
    ]
    assert [i["role"] for i in war1_issuances] == ["market_maker", "retail", "retail"]
    assert [i["decision"] for i in war1_issuances] == ["widen_spread", "chase", "contrarian"]
    mm_issuance = war1_issuances[0]
    assert public_observation(room, war1_variant) is not None
    assert WAR1_TEXT in _feed_texts(room)
    assert _one(room, "SELECT scenario_outcome FROM news WHERE card_id = ? AND variant_id IS NULL", (war1_card_id,)) == {"scenario_outcome": "SUCCESS"}
    # Public broadcast delivered the exact variant to both bot accounts.
    for bot_account in (RET_A, RET_B):
        assert _rows(
            room,
            "SELECT delivery_id FROM news_deliveries WHERE variant_id = ? AND to_player_id = ?",
            (war1_variant, bot_account),
        )

    trace_ret_a = latest_trace(room, account_id=RET_A, variant_id=war1_variant)
    trace_ret_b = latest_trace(room, account_id=RET_B, variant_id=war1_variant)
    assert trace_ret_a is not None and trace_ret_b is not None
    assert trace_ret_a["guidance_id"] == "world-war-1-guidance"
    assert trace_ret_a["noticed"] is True
    assert trace_ret_a["outcome"] == "FILLED"
    decision_a = trace_ret_a["judgment"]["decisions"][0]
    assert decision_a["symbol"] == "AAA" and decision_a["action"] == "SELL"
    assert decision_a["judgment_mode"] == "follow"
    assert decision_a["guidance_applied"] is True
    assert decision_a["size_multiplier"] == pytest.approx(2.0)
    assert any(m.get("type") == "system_guidance" for m in trace_ret_a["materials"])
    visible_a = next(m for m in trace_ret_a["materials"] if m.get("type") == "visible_news")
    assert visible_a["text"] == WAR1_TEXT
    assert trace_ret_a["fills"], "chase seller must record the real matching fill"
    assert any(
        f.get("sell_account_id") == RET_A and f.get("symbol") == "AAA"
        for f in trace_ret_a["fills"]
    )
    assert any(
        o.get("symbol") == "AAA" and o.get("side") == "SELL"
        for o in trace_ret_a["orders"]
    )

    assert trace_ret_b["guidance_id"] == "world-war-1-guidance"
    assert trace_ret_b["noticed"] is True
    assert trace_ret_b["outcome"] == "FILLED"
    decision_b = trace_ret_b["judgment"]["decisions"][0]
    # Same bearish visible war text; the trusted contrarian guidance buys BBB.
    assert decision_b["symbol"] == "BBB" and decision_b["action"] == "BUY"
    assert decision_b["judgment_mode"] == "contrarian"
    assert decision_b["guidance_applied"] is True
    assert decision_b["size_multiplier"] == pytest.approx(1.2)
    assert trace_ret_b["fills"], "contrarian buyer must record the real matching fill"
    assert any(
        f.get("buy_account_id") == RET_B and f.get("symbol") == "BBB"
        for f in trace_ret_b["fills"]
    )
    assert any(
        o.get("symbol") == "BBB" and o.get("side") == "BUY"
        for o in trace_ret_b["orders"]
    )
    # Once-only reactions: the bot guidance slots are spent; the MM still has
    # both of its two guided rounds available until its next tick.
    assert guidance_remaining(room, war1_issuances[1], RET_A) == 0
    assert guidance_remaining(room, war1_issuances[2], RET_B) == 0
    assert guidance_remaining(room, mm_issuance, "mm:test") == 2

    aaa_trades_after_war1 = trades_for(room, "AAA")
    bbb_trades_after_war1 = trades_for(room, "BBB")
    assert aaa_trades_after_war1, "the war must produce real AAA fills"
    assert bbb_trades_after_war1, "the war must produce real BBB fills"
    assert all(float(tr["price"]) < ALICE_SELL_PRICE for tr in aaa_trades_after_war1)
    # Alice's resting order stayed live and unfilled through the war reaction.
    alice_order_after_war1 = _order_by_id(room, alice_order_id)
    assert alice_order_after_war1["status"] == "OPEN"
    assert alice_order_after_war1["quantity_remaining"] == pytest.approx(ALICE_INITIAL_AAA)
    assert _one(
        room,
        "SELECT COUNT(*) AS n FROM events WHERE event_type IN ('trade.executed','EventType.TRADE_EXECUTED') "
        "AND (json_extract(payload_json, '$.buy_account_id') = 'user:alice' "
        "OR json_extract(payload_json, '$.sell_account_id') = 'user:alice')",
    ) == {"n": 0}
    assert _snapshot(room, "user:alice")["cash"] == pytest.approx(
        ALICE_INITIAL_CASH - TOTAL_AUTHORIZATION_SPEND + RESALE_PRICE
    )
    assert _snapshot(room, "user:alice")["positions"].get("AAA", 0.0) == pytest.approx(ALICE_INITIAL_AAA)

    # ------------------------------------------------------------------
    # 7. Real market maker reacts to the same trusted guidance, crossing real
    #    resting liquidity; Alice's higher ask is left unfilled.
    # ------------------------------------------------------------------
    with in_room(room):
        cancel_orders_by_account("mm:test")
        # Liquidity placed after clearing baseline MM quotes so it only crosses
        # the guided MM quotes (as in the MM guidance test).
        liq_sell_id, liq_sell_matches = submit_limit_order(
            account_id="user:liquidity", symbol="AAA", side="SELL", price=9.00, quantity=100.0
        )
        liq_buy_id, liq_buy_matches = submit_limit_order(
            account_id="user:liqbuyer", symbol="BBB", side="BUY", price=21.00, quantity=50.0
        )
    assert liq_sell_matches == [] and liq_buy_matches == []
    with in_room(room):
        guided_matches = mm.tick_once(now=t(65), record_trace=True)
    assert guided_matches, "guided market maker tick must produce real matches"

    trace_mm = latest_trace(room, account_id="mm:test", role=trace_service.ROLE_MARKET_MAKER)
    assert trace_mm is not None
    assert trace_mm["trace_id"] != baseline_trace["trace_id"]
    assert trace_mm["guidance_id"] == "world-war-1-guidance"
    assert trace_mm["noticed"] is True
    assert trace_mm["outcome"] == "FILLED"
    assert trace_mm["judgment"]["guidance_applied"], "MM trace must show applied trusted guidance"
    mm_quotes = {q["symbol"]: q for q in trace_mm["judgment"]["quotes"]}
    aaa_quote = mm_quotes["AAA"]
    bbb_quote = mm_quotes["BBB"]
    assert aaa_quote["effective_spread"] == pytest.approx(aaa_quote["base_spread"] * 3.0, rel=1e-6)
    assert bbb_quote["effective_spread"] == pytest.approx(bbb_quote["base_spread"] * 3.0, rel=1e-6)
    assert aaa_quote["effective_spread"] > base_spread_aaa
    assert bbb_quote["effective_spread"] > base_spread_bbb
    assert aaa_quote["qty"] == pytest.approx(max(aaa_quote["base_qty"] * 0.4, 1.0), rel=1e-6)
    assert bbb_quote["qty"] == pytest.approx(max(bbb_quote["base_qty"] * 0.4, 1.0), rel=1e-6)
    assert aaa_quote["qty"] < base_qty_aaa
    assert bbb_quote["qty"] < base_qty_bbb
    assert aaa_quote["guidance_issuance_ids"] and bbb_quote["guidance_issuance_ids"]
    assert any(m.get("type") == "system_guidance" for m in trace_mm["materials"])
    mm_visible = next(
        m for m in trace_mm["materials"] if m.get("type") == "system_guidance"
    )["visible_news"]
    assert mm_visible["text"] == WAR1_TEXT
    assert trace_mm["fills"], "guided MM must record real fills"
    assert any(f.get("buy_account_id") == "mm:test" and f.get("symbol") == "AAA" for f in trace_mm["fills"])
    assert any(f.get("sell_account_id") == "mm:test" and f.get("symbol") == "BBB" for f in trace_mm["fills"])
    assert guidance_remaining(room, mm_issuance, "mm:test") == 1
    # Alice's ask was not touched even while the guided MM traded.
    alice_order_after_mm = _order_by_id(room, alice_order_id)
    assert alice_order_after_mm["status"] == "OPEN"
    assert alice_order_after_mm["quantity_remaining"] == pytest.approx(ALICE_INITIAL_AAA)
    assert all(
        float(tr["price"]) < ALICE_SELL_PRICE for tr in trades_for(room, "AAA")
    )

    # ------------------------------------------------------------------
    # 8. Player-visible destroy notice (real receipt is holder-only; see
    #    module docstring).  The notice quotes the real receipt id.
    # ------------------------------------------------------------------
    notice_text = DESTROY_NOTICE_TEMPLATE.format(receipt_id=destroy_receipt_id)
    with in_room(room):
        notice_card_id, _ = news.create_card(
            kind="RUMOR",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"note": "player-authored destroy notice"},
            symbols=["AAA"],
            tags=["destroy_receipt"],
            actor_id="user:alice",
            now=t(80),
        )
        notice_variant_id, _ = news.emit_variant(
            card_id=notice_card_id,
            author_id="user:alice",
            text=notice_text,
            now=t(80),
        )
        notice_delivered, notice_broadcast_event = news.broadcast_variant(
            variant_id=notice_variant_id,
            channel="GLOBAL_MANDATORY",
            visibility_level="NORMAL",
            actor_id="user:alice",
            now=t(80),
        )
    assert notice_delivered >= 1
    assert notice_broadcast_event is not None
    assert notice_text in _feed_texts(room)
    for account in ("user:bob", RET_A, RET_B):
        assert _rows(
            room,
            "SELECT delivery_id FROM news_deliveries WHERE variant_id = ? AND to_player_id = ?",
            (notice_variant_id, account),
        ), f"destroy notice must be publicly delivered to {account}"
    assert _one(room, "SELECT COUNT(*) AS n FROM events WHERE event_id = ?", (str(notice_broadcast_event.event_id),)) == {"n": 1}
    # The notice is a player claim; the receipt itself remains holder-verifiable
    # and non-party access stays denied.  Copying the notice grants no right.
    with in_room(room):
        assert inventory.get_receipt("user:alice", destroy_receipt_id)["payload"]["status"] == "DESTROYED"
        with pytest.raises(MarketError):
            inventory.get_receipt("user:bob", destroy_receipt_id)
        with pytest.raises(MarketError) as excinfo:
            inventory.consume_intervention("user:bob", destroyed["instance_id"], action="WORLD_WAR_LAUNCH")
    assert "INSTANCE_NOT_FOUND" in str(excinfo.value)

    # ------------------------------------------------------------------
    # 9. T=100: sync the first war's plot outcome; war2 is not due yet.
    # ------------------------------------------------------------------
    run_tick(engine, room, t(100))
    assert _one(room, "SELECT outcome FROM world_plot_candidates WHERE candidate_id = 'plot:world-war:1'") == {"outcome": "SUCCESS"}
    assert _one(room, "SELECT status FROM world_plot_instances WHERE instance_id = ?", ("world-war#1",)) == {
        "status": "OCCURRED"
    }
    assert _one(room, "SELECT COUNT(*) AS n FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (war2_card_id,)) == {"n": 0}
    assert len(_rows(room, "SELECT * FROM world_fact_records WHERE fact_key = 'world:war:2:began'")) == 0

    # ------------------------------------------------------------------
    # 10. Consume the second authorization at t=150: new occurrence with
    #     explicit aftermath chain and premises on the first war.
    # ------------------------------------------------------------------
    with in_room(room):
        result2 = inventory.consume_intervention(
            "user:alice",
            war2["instance_id"],
            action="WORLD_WAR_LAUNCH",
            now=t(150),
        )
    effect2 = result2["world_effect"]
    assert effect2["status"] == "EXECUTED" and effect2["simulated"] is False
    assert effect2["occurred_fact_key"] == "world:war:2:began"
    assert effect2["aftermath_fact_key"] == "world:war:2:armistice"
    assert effect2["plot_instance_id"] == "world-war#2"
    assert effect2["plot_instance_sequence"] == 2
    assert effect2["aftermath_of"] == "world-war#1"
    assert effect2["candidate_id"] == "plot:world-war:2"
    assert effect2["scenario_card_id"] == war2_card_id
    assert effect2["publication"]["card_id"]
    assert _one(room, "SELECT status FROM rights WHERE credential_id = ?", (war2["credential_id"],)) == {"status": "USED"}

    fact2 = _one(room, "SELECT * FROM world_fact_records WHERE fact_key = 'world:war:2:began'")
    assert fact2 is not None and fact2["status"] == "OCCURRED"
    assert fact2["occurred_at"] == t(150).isoformat()
    attrs2 = json.loads(fact2["attributes_json"])
    assert attrs2["aftermath_of"] == "world-war#1"
    assert attrs2["war_index"] == 2
    assert attrs2["market_instance_id"] == war2["instance_id"]
    assert len(_rows(room, "SELECT * FROM world_fact_records WHERE fact_key = 'world:war:1:began'")) == 1
    assert len(_rows(room, "SELECT * FROM world_fact_publications WHERE fact_key = 'world:war:2:began'")) == 1

    instances = _rows(
        room,
        "SELECT * FROM world_plot_instances WHERE template_key = 'world-war' ORDER BY sequence ASC",
    )
    assert [
        (i["instance_id"], i["sequence"], i["aftermath_of_instance_id"], i["occurred_fact_key"], i["status"])
        for i in instances
    ] == [
        ("world-war#1", 1, None, "world:war:1:began", "OCCURRED"),
        ("world-war#2", 2, "world-war#1", "world:war:2:began", "ACTIVE"),
    ]
    with in_room(room):
        evaluations = {c["candidate_id"]: c for c in world_plot.evaluate_candidates(now=t(150))}
    war2_eval = evaluations["plot:world-war:2"]
    assert war2_eval["decision"] == "READY"
    assert war2_eval["candidate_outcome"] == "READY"
    assert war2_eval["instance"]["aftermath_of"] == "world-war#1"
    aftermath = war2_eval["instance"]["aftermath"]
    assert aftermath["instance_id"] == "world-war#1"
    assert aftermath["occurred_fact_key"] == "world:war:1:began"
    assert aftermath["occurred_fact_state"] == "PUBLISHED"
    premise_status = {p["premise"]["fact_key"]: p["status"] for p in war2_eval["premises"]}
    assert premise_status == {"world:war:1:began": "TRUE", "world:war:2:began": "TRUE"}
    assert evaluations["plot:world-war:1"]["candidate_outcome"] == "SUCCESS"

    # ------------------------------------------------------------------
    # 11. T=200: second war notice publishes + its bot guidance reacts;
    #     T=210 syncs the second plot outcome.
    # ------------------------------------------------------------------
    # A resting seller above every current BBB bid gives the second war's
    # contrarian buyer a real counterparty (placed after the first war's MM
    # quotes, so it can only be reached by the second war's reaction).
    with in_room(room):
        cancel_orders_by_account("mm:test")
        # Clear the first war's residual liquidity bid so it cannot absorb the
        # second war's buyer before the new resting seller.
        cancel_orders_by_account("user:liqbuyer")
        best_bbb_bid = _one(
            room,
            "SELECT MAX(price) AS p FROM orders WHERE symbol = 'BBB' AND side = 'BUY' "
            "AND status IN ('OPEN', 'PARTIAL_FILLED')",
        )
        best_bid = float(best_bbb_bid["p"] or 0.0) if best_bbb_bid else 0.0
        liq2_price = max(20.50, round(best_bid + 0.02, 4))
        liq2_sell_id, liq2_sell_matches = submit_limit_order(
            account_id="user:liquidity2", symbol="BBB", side="SELL", price=liq2_price, quantity=30.0
        )
    assert liq2_sell_matches == [], f"liquidity2 sell at {liq2_price} crossed an existing bid {best_bid}"
    run_tick(engine, room, t(200))

    war2_variant = variant_for_card(room, war2_card_id)
    assert WAR2_TEXT in _feed_texts(room)
    assert public_observation(room, war2_variant) is not None
    assert _one(room, "SELECT scenario_outcome FROM news WHERE card_id = ? AND variant_id IS NULL", (war2_card_id,)) == {"scenario_outcome": "SUCCESS"}
    war2_issuances = list_issuances(room, variant_id=war2_variant)
    assert [i["guidance_id"] for i in war2_issuances] == ["world-war-2-guidance", "world-war-2-guidance"]
    assert [i["decision"] for i in war2_issuances] == ["chase", "contrarian"]
    for bot_account in (RET_A, RET_B):
        assert _rows(
            room,
            "SELECT delivery_id FROM news_deliveries WHERE variant_id = ? AND to_player_id = ?",
            (war2_variant, bot_account),
        ), f"second war broadcast must be delivered to {bot_account}"

    trace2_a = latest_trace(room, account_id=RET_A, variant_id=war2_variant)
    trace2_b = latest_trace(room, account_id=RET_B, variant_id=war2_variant)
    assert trace2_a is not None and trace2_b is not None
    assert trace2_a["guidance_id"] == "world-war-2-guidance"
    assert trace2_a["judgment"]["decisions"][0]["symbol"] == "AAA"
    assert trace2_a["judgment"]["decisions"][0]["action"] == "SELL"
    assert trace2_a["judgment"]["decisions"][0]["guidance_applied"] is True
    assert trace2_b["guidance_id"] == "world-war-2-guidance"
    assert trace2_b["judgment"]["decisions"][0]["symbol"] == "BBB"
    assert trace2_b["judgment"]["decisions"][0]["action"] == "BUY"
    assert trace2_b["judgment"]["decisions"][0]["guidance_applied"] is True
    assert trace2_b["orders"], "second war contrarian buyer must submit a real order"
    assert trace2_b["fills"], "second war contrarian buyer should fill against resting BBB liquidity"
    assert any(
        f.get("buy_account_id") == RET_B and f.get("symbol") == "BBB"
        for f in trace2_b["fills"]
    )

    run_tick(engine, room, t(210))
    assert _one(room, "SELECT outcome FROM world_plot_candidates WHERE candidate_id = 'plot:world-war:2'") == {"outcome": "SUCCESS"}
    assert _one(room, "SELECT status FROM world_plot_instances WHERE instance_id = ?", ("world-war#2",)) == {
        "status": "OCCURRED"
    }
    assert _one(room, "SELECT status FROM world_plot_instances WHERE instance_id = ?", ("world-war#1",)) == {
        "status": "OCCURRED"
    }
    assert len(_rows(room, "SELECT * FROM events WHERE event_type = ?", (world_intervention.WORLD_ACTION_EVENT,))) == 2
    assert _one(room, "SELECT COUNT(*) AS n FROM rights WHERE status = 'ACTIVE' AND kind = 'WORLD_INTERVENTION' AND holder_id = 'user:bob'") == {"n": 1}

    # ------------------------------------------------------------------
    # 12. Final records: receipts, facts, news, traces, orders, fills,
    #     positions and P&L.  No hand-set fills/prices/post-setup edits.
    # ------------------------------------------------------------------
    alice_order_final = _order_by_id(room, alice_order_id)
    assert alice_order_final["status"] == "OPEN"
    assert alice_order_final["quantity_remaining"] == pytest.approx(ALICE_INITIAL_AAA)
    assert _snapshot(room, "user:alice")["positions"].get("AAA", 0.0) == pytest.approx(ALICE_INITIAL_AAA)
    assert all(
        float(tr["price"]) < ALICE_SELL_PRICE for tr in trades_for(room, "AAA")
    ), "no real AAA fill should reach Alice's resting ask"

    final_prices = _last_prices(room)
    final_snapshots = {account: _snapshot(room, account) for account in ACCOUNTS}
    # Cash is conserved except for the four authorization purchases, which
    # leave Alice's account to the system; resale and every trade are internal.
    total_cash = sum(snap["cash"] for snap in final_snapshots.values())
    assert total_cash == pytest.approx(sum(INITIAL_CASH.values()) - TOTAL_AUTHORIZATION_SPEND)
    # Shares are conserved: all fills are transfers via matching.
    for symbol in ("AAA", "BBB", "CCC"):
        expected = sum(
            (pos or {}).get(symbol, 0.0) for pos in INITIAL_POSITIONS.values()
        )
        actual = sum(snap["positions"].get(symbol, 0.0) for snap in final_snapshots.values())
        assert actual == pytest.approx(expected)
    assert all(
        qty >= -1e-9
        for snap in final_snapshots.values()
        for qty in snap["positions"].values()
    ), "no account may end with a short position"

    alice = final_snapshots["user:alice"]
    alice_equity = _equity(alice, final_prices)
    alice_initial_equity = ALICE_INITIAL_CASH + ALICE_INITIAL_AAA * 10.0
    alice_pnl = alice_equity - alice_initial_equity
    # Alice's cash only moved by authorization purchases + resale; her shares
    # never traded (the limit sell stayed unfilled, and the short was rejected).
    assert alice["cash"] == pytest.approx(
        ALICE_INITIAL_CASH - TOTAL_AUTHORIZATION_SPEND + RESALE_PRICE
    )
    assert alice_equity == pytest.approx(alice["cash"] + ALICE_INITIAL_AAA * final_prices["AAA"])
    assert alice_pnl == pytest.approx(
        -TOTAL_AUTHORIZATION_SPEND + RESALE_PRICE + ALICE_INITIAL_AAA * (final_prices["AAA"] - 10.0)
    )
    # Authorization economics: 3 authorizations ended (destroyed/consumed) and
    # one was resold for 2500; the destroyed receipt's cost is unrecovered and
    # the unfilled sell means she still carries the full 300-share market risk.
    assert alice_pnl < 0
    alice_market_pnl = ALICE_INITIAL_AAA * (final_prices["AAA"] - 10.0)
    assert alice_pnl == pytest.approx(
        -(TOTAL_AUTHORIZATION_SPEND - RESALE_PRICE) + alice_market_pnl
    )

    bob = final_snapshots["user:bob"]
    assert bob["cash"] == pytest.approx(BOB_INITIAL_CASH - RESALE_PRICE)
    assert bob["positions"] == {}
    # Bob still owns a valid unused authorization (gamma) bought for 2500.
    with in_room(room):
        bob_holding = inventory.get_instance("user:bob", sold["instance_id"])
    assert bob_holding["owned"] is True and bob_holding["action"]["available"] is True
    assert _one(room, "SELECT holder_id, status FROM rights WHERE credential_id = ?", (sold["credential_id"],)) == {
        "holder_id": "user:bob",
        "status": "ACTIVE",
    }

    # Reconcile every account's cash and positions against the real fills that
    # the reaction traces recorded.  Nothing here is hand-set: each fill is a
    # settled matching trade, and the only external cash flows are Alice's four
    # authorization purchases and the internal resale to Bob.
    trace_fill_rows = _rows(
        room, "SELECT fills_json FROM market_reaction_traces ORDER BY rowid ASC"
    )
    trace_fills = [
        fill
        for row in trace_fill_rows
        for fill in json.loads(row["fills_json"] or "[]")
    ]
    assert trace_fills, "the composite must contain real matching fills"

    def _net_cash(account: str) -> float:
        total = 0.0
        for fill in trace_fills:
            amount = float(fill["price"]) * float(fill["quantity"])
            if fill.get("buy_account_id") == account:
                total -= amount
            if fill.get("sell_account_id") == account:
                total += amount
        return total

    for account in ACCOUNTS:
        base_cash = INITIAL_CASH[account]
        if account == "user:alice":
            base_cash += -TOTAL_AUTHORIZATION_SPEND + RESALE_PRICE
        if account == "user:bob":
            base_cash += -RESALE_PRICE
        assert final_snapshots[account]["cash"] == pytest.approx(
            base_cash + _net_cash(account)
        ), f"cash mismatch for {account}"
        for symbol in ("AAA", "BBB", "CCC"):
            base_qty = INITIAL_POSITIONS.get(account, {}).get(symbol, 0.0)
            for fill in trace_fills:
                if fill.get("symbol") != symbol:
                    continue
                qty = float(fill["quantity"])
                if fill.get("buy_account_id") == account:
                    base_qty += qty
                if fill.get("sell_account_id") == account:
                    base_qty -= qty
            assert final_snapshots[account]["positions"].get(symbol, 0.0) == pytest.approx(
                base_qty
            ), f"{symbol} position mismatch for {account}"

    # Aggregate P&L is the mark-to-market move on the conserved share supply
    # minus the external authorization spend; no value is created by the test.
    seed_prices = {"AAA": 10.0, "BBB": 20.0, "CCC": 30.0}
    initial_equity_by_account = {
        account: INITIAL_CASH[account]
        + sum(
            qty * seed_prices[symbol]
            for symbol, qty in INITIAL_POSITIONS.get(account, {}).items()
        )
        for account in ACCOUNTS
    }
    final_equity_by_account = {
        account: _equity(final_snapshots[account], final_prices)
        for account in ACCOUNTS
    }
    pnl_by_account = {
        account: final_equity_by_account[account] - initial_equity_by_account[account]
        for account in ACCOUNTS
    }
    initial_shares = {
        symbol: sum(
            (positions or {}).get(symbol, 0.0)
            for positions in INITIAL_POSITIONS.values()
        )
        for symbol in ("AAA", "BBB", "CCC")
    }
    expected_total_pnl = sum(
        initial_shares[symbol] * (final_prices[symbol] - seed_prices[symbol])
        for symbol in initial_shares
    ) - TOTAL_AUTHORIZATION_SPEND
    assert sum(pnl_by_account.values()) == pytest.approx(expected_total_pnl)
    assert pnl_by_account["user:alice"] == pytest.approx(alice_pnl)
    assert pnl_by_account["user:bob"] == pytest.approx(-RESALE_PRICE)

    # Bots' final positions reflect their real guided fills exactly.
    ret_a = final_snapshots[RET_A]
    ret_b = final_snapshots[RET_B]
    ret_a_sold_aaa = sum(
        float(f["quantity"])
        for trace in (trace_ret_a, trace2_a)
        for f in (trace.get("fills") or [])
        if f.get("sell_account_id") == RET_A and f.get("symbol") == "AAA"
    )
    ret_b_bought_bbb = sum(
        float(f["quantity"])
        for trace in (trace_ret_b, trace2_b)
        for f in (trace.get("fills") or [])
        if f.get("buy_account_id") == RET_B and f.get("symbol") == "BBB"
    )
    assert ret_a["positions"]["AAA"] == pytest.approx(RET_AAA - ret_a_sold_aaa)
    assert ret_b["positions"]["BBB"] == pytest.approx(RET_BBB + ret_b_bought_bbb)
    assert ret_a_sold_aaa > 0 and ret_b_bought_bbb > 0
    assert ret_a["cash"] > RET_CASH  # chase seller was paid
    assert ret_b["cash"] < RET_CASH  # contrarian buyer paid
    # MM's guided tick produced fills on both sides; its cash/positions moved.
    mm_snap = final_snapshots["mm:test"]
    assert mm_snap["cash"] != pytest.approx(MM_CASH) or mm_snap["positions"]["AAA"] != pytest.approx(MM_AAA)
    assert any(f.get("buy_account_id") == "mm:test" for f in trace_mm["fills"])
    assert any(f.get("sell_account_id") == "mm:test" for f in trace_mm["fills"])
    # Liquidity providers' real fills are reflected as well.
    liq_sold_aaa = sum(
        float(f["quantity"])
        for f in trace_mm["fills"]
        if f.get("sell_account_id") == "user:liquidity" and f.get("symbol") == "AAA"
    )
    liq_bought_bbb = sum(
        float(f["quantity"])
        for f in trace_mm["fills"]
        if f.get("buy_account_id") == "user:liqbuyer" and f.get("symbol") == "BBB"
    )
    liq2_sold_bbb = sum(
        float(f["quantity"])
        for trace in (trace_ret_b, trace2_b)
        for f in (trace.get("fills") or [])
        if f.get("sell_account_id") == "user:liquidity2" and f.get("symbol") == "BBB"
    )
    assert liq_sold_aaa > 0
    assert final_snapshots["user:liquidity"]["positions"]["AAA"] == pytest.approx(LIQ_AAA - liq_sold_aaa)
    assert final_snapshots["user:liqbuyer"]["positions"].get("BBB", 0.0) == pytest.approx(liq_bought_bbb)
    assert liq2_sold_bbb > 0
    assert final_snapshots["user:liquidity2"]["positions"]["BBB"] == pytest.approx(LIQ2_BBB - liq2_sold_bbb)

    # Recorded evidence: facts, publications, news, receipts, traces, orders.
    all_facts = _rows(room, "SELECT fact_key, status FROM world_fact_records ORDER BY fact_key")
    assert all_facts == [
        {"fact_key": "world:war:1:began", "status": "OCCURRED"},
        {"fact_key": "world:war:2:began", "status": "OCCURRED"},
    ]
    assert len(_rows(room, "SELECT * FROM world_fact_publications WHERE fact_key = 'world:war:1:began'")) == 1
    assert len(_rows(room, "SELECT * FROM world_fact_publications WHERE fact_key = 'world:war:2:began'")) == 1
    feed = _feed_texts(room)
    for expected_text in (
        WAR1_TEXT,
        WAR2_TEXT,
        notice_text,
    ):
        assert expected_text in feed
    report_cards = {
        effect1["publication"]["card_id"],
        effect2["publication"]["card_id"],
    }
    assert len(report_cards) == 2
    for card_id in report_cards:
        assert _one(room, "SELECT COUNT(*) AS n FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (card_id,)) == {"n": 1}
    # Every receipt is stored and the receipt/action trail is complete.
    consume_receipts = _rows(room, "SELECT * FROM news_market_receipts WHERE receipt_type = 'CONSUME' ORDER BY rowid ASC")
    assert len(consume_receipts) == 2
    for row in consume_receipts:
        payload = json.loads(row["payload_json"])
        effect = payload["world_effect"]
        assert effect["simulated"] is False and effect["status"] == "EXECUTED"
        assert effect["occurred_fact_key"] in {"world:war:1:began", "world:war:2:began"}
    assert _one(room, "SELECT COUNT(*) AS n FROM news_market_receipts WHERE receipt_type = 'DESTROY'") == {"n": 1}
    assert _one(room, "SELECT COUNT(*) AS n FROM news_market_receipts WHERE receipt_type = 'TRANSFER'") == {"n": 1}
    assert _one(room, "SELECT COUNT(*) AS n FROM news_market_receipts WHERE receipt_type = 'PURCHASE'") == {"n": 4}
    # Traces: baseline MM + guided MM + 4 bot reactions (2 per war).
    trace_rows = _rows(room, "SELECT trace_id, role, account_id, variant_id, guidance_id, outcome FROM market_reaction_traces ORDER BY rowid ASC")
    assert sum(1 for r in trace_rows if r["role"] == "market_maker") == 2
    trader_traces = [r for r in trace_rows if r["role"] == "trader"]
    assert {r["account_id"] for r in trader_traces} == {RET_A, RET_B}
    assert sum(1 for r in trader_traces if r["variant_id"] == war1_variant) >= 2
    assert sum(1 for r in trader_traces if r["variant_id"] == war2_variant) >= 2
    assert {war1_variant, war2_variant} <= {r["variant_id"] for r in trader_traces}
    # Orders: Alice's resting sell is still an open order; bots/MM/liquidity
    # orders and fills are in the real books/ledger.
    assert _one(room, "SELECT status FROM orders WHERE order_id = ?", (alice_order_id,)) == {"status": "OPEN"}
    assert all(
        o["account_id"] != "user:alice" or o["order_id"] == alice_order_id
        for o in orders_for(room, "user:alice")
    )
    assert any(o["account_id"] == RET_A and o["symbol"] == "AAA" and o["side"] == "SELL" for o in _rows(room, "SELECT * FROM orders"))
    assert any(o["account_id"] == RET_B and o["symbol"] == "BBB" and o["side"] == "BUY" for o in _rows(room, "SELECT * FROM orders"))
    assert any(o["account_id"] == "mm:test" for o in _rows(room, "SELECT * FROM orders"))
    # Fills are real trade events with matching ledger settlement, not test-inserted.
    trade_event_rows = _rows(room, "SELECT event_id, payload_json FROM events WHERE event_type IN ('trade.executed', 'EventType.TRADE_EXECUTED')")
    assert trade_event_rows
    for row in trade_event_rows:
        payload = json.loads(row["payload_json"])
        assert float(payload.get("quantity") or 0.0) > 0.0
        assert float(payload.get("price") or 0.0) > 0.0
        assert payload.get("buy_account_id") and payload.get("sell_account_id")
    # Reported P&L decomposition for the operator (recorded in the test):
    #   -12,600 authorization spend + 2,500 resale + 300 * (last_AAA - 10)
    assert set(final_prices) == {"AAA", "BBB", "CCC"}
    assert all(price > 0 for price in final_prices.values())
    assert alice_pnl == pytest.approx(
        -TOTAL_AUTHORIZATION_SPEND
        + RESALE_PRICE
        + ALICE_INITIAL_AAA * (final_prices["AAA"] - 10.0)
    )
