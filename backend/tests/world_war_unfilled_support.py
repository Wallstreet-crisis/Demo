"""Support constants/helpers/fixtures for ``test_world_war_unfilled_order``.

Not a pytest test module.  It keeps the composite scenario's constants,
package/store builders, DB read helpers, reconciliation helpers and the
LLM-forbid fixture out of the test file so the end-to-end test stays below the
1200-line guideline while its single test body and assertions remain intact.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

import pytest

from market_reaction_support import card, in_room, query
from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.infra.sqlite.market import get_last_price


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
