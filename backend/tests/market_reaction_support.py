"""Isolated fixtures for system-guidance / real market-reaction tests.

Everything runs against per-test SQLite files under ``tmp_path`` via
``world_template_support.WorldEnv``; no default room DB, studio DB, network or
model call is touched.  The helper builds a real Studio-style world package,
pins it into a room snapshot, boots the room, and drives the production
scenario tick + delivery boundary + real matching engine.
"""
from __future__ import annotations

import asyncio
import json
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = Path(__file__).resolve().parent
for _path in (str(SRC), str(TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from world_template_support import EPOCH, WorldEnv, iso  # noqa: E402

from ifrontier.infra.sqlite import news as news_db  # noqa: E402
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot  # noqa: E402
from ifrontier.infra.sqlite.market import record_trade  # noqa: E402
from ifrontier.infra.sqlite.securities import list_securities, upsert_security  # noqa: E402
from ifrontier.services import world_template_room as room_store  # noqa: E402
from ifrontier.services.commonbot_emergency import (  # noqa: E402
    CommonBotCohortConfig,
    CommonBotEmergencyRunner,
)
from ifrontier.services.news import NewsService  # noqa: E402
from ifrontier.services.news_tick import NewsTickEngine  # noqa: E402
from news_time_legacy import ensure_default_legacy_timing  # noqa: E402

# Old immediate-reaction helpers default to legacy timing unless a new timed
# test explicitly pins `IF_NEWS_TIMING_MODE=timed` before constructing its app
# / engine (and asserts `news_time.timing_mode() == "timed"`).
ensure_default_legacy_timing()


DEFAULT_SYMBOLS = (
    ("AAA", "TECH", 10.0),
    ("BBB", "TECH", 20.0),
    ("CCC", "FINANCE", 30.0),
)


@contextmanager
def in_room(room: str):
    token = room_id_var.set(room)
    try:
        yield
    finally:
        room_id_var.reset(token)


def t(seconds: int) -> datetime:
    return EPOCH + timedelta(seconds=int(seconds))


def card(
    local_id: str,
    *,
    kind: str = "RUMOR",
    text: str,
    symbols: Sequence[str] = ("AAA",),
    tags: Sequence[str] = ("scenario",),
    guidance: Optional[Dict[str, Any]] = None,
    delivery_plan: Optional[Dict[str, Any]] = None,
    schedule_offset: int = 10,
    failure_outcome: Optional[Dict[str, Any]] = None,
    publisher_id: str = "system",
    truth_payload: Optional[Dict[str, Any]] = None,
    world_v1: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    success_criteria: Dict[str, Any] = {}
    if guidance is not None:
        success_criteria["system_guidance"] = guidance
    if delivery_plan is not None:
        success_criteria["delivery_plan"] = delivery_plan
    if world_v1 is not None:
        success_criteria["world_v1"] = world_v1
    return {
        "local_id": local_id,
        "kind": kind,
        "text": text,
        "symbols": list(symbols),
        "tags": list(tags),
        "publisher_id": publisher_id,
        "author_id": publisher_id,
        "truth_payload": dict(truth_payload or {}),
        "rarity": "RARE",
        "faction": "PRESS",
        "parent_local_id": None,
        "activation_prob": 1.0,
        "schedule": {"mode": "relative", "offset_seconds": int(schedule_offset)},
        "scheduled_at": "2026-01-01T00:00:00+00:00",
        "success_criteria": success_criteria,
        "failure_outcome": dict(failure_outcome or {}),
        "variants": [],
    }


def package(cards: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "format": "ifrontier.world_package",
        "format_version": 2,
        "background_story": "系统指引与真实市场反应测试世界。",
        "worldview": {
            "featured_symbols": ["AAA", "BBB"],
            "market_open_note": "开市",
            "market_close_note": "闭市",
            "holiday_note": "假日",
            "overview_note": "反应测试",
        },
        "metadata": {"name": "reaction-test", "time_mode": "relative"},
        "news_store_items": [],
        "cards": list(cards),
    }


def prepare_room(
    env: WorldEnv,
    pkg: Dict[str, Any],
    *,
    label: str = "reaction",
    room_id: Optional[str] = None,
    extra_settings: Optional[Dict[str, Any]] = None,
) -> tuple[str, Dict[str, str]]:
    """Create a room with a frozen snapshot from ``pkg`` (Studio -> snapshot)."""
    room = room_id or f"reaction-{label}-{uuid4().hex[:8]}"
    env.create_room(room, extra_settings=extra_settings)
    prepared = room_store.prepare_room_world_template(room, package=pkg, actor_id="author")
    snapshot = prepared["snapshot"]
    card_map = {str(c["local_id"]): str(c["card_id"]) for c in snapshot.get("cards") or []}
    env.initialize_room(room)
    return room, card_map


def setup_market(room: str, symbols: Sequence[tuple] = DEFAULT_SYMBOLS) -> None:
    """Halt default genesis securities and install only the test symbols.

    A zero-quantity genesis trade anchors the last price/price series without
    creating a real fill (matching the default security bootstrap).
    """
    wanted = {str(sym).upper() for sym, _sector, _price in symbols}
    with in_room(room):
        for sec in list_securities(status="TRADABLE"):
            if sec.symbol.upper() not in wanted:
                upsert_security(
                    symbol=sec.symbol,
                    sector=sec.sector,
                    status="HALTED",
                    seed_price=float(sec.seed_price),
                )
        for symbol, sector, price in symbols:
            upsert_security(symbol=symbol, sector=sector, status="TRADABLE", seed_price=float(price))
            record_trade(
                symbol=symbol,
                price=float(price),
                quantity=0.0,
                occurred_at=EPOCH,
                event_id=f"genesis:{symbol}:{uuid4().hex[:8]}",
            )


def make_account(
    room: str,
    account_id: str,
    *,
    cash: float = 100_000.0,
    positions: Optional[Dict[str, float]] = None,
    owner_type: str = "user",
    news_user: bool = False,
) -> None:
    with in_room(room):
        create_account(account_id, owner_type=owner_type, initial_cash=float(cash))
        conn = get_connection()
        with conn:
            for symbol, quantity in (positions or {}).items():
                conn.execute(
                    "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?) "
                    "ON CONFLICT(account_id, symbol) DO UPDATE SET quantity = excluded.quantity",
                    (str(account_id).lower(), str(symbol).upper(), float(quantity)),
                )
        if news_user:
            news_db.create_user(account_id)


def cohort(
    cohort_id: str,
    account_id: str,
    *,
    bot_id: Optional[str] = None,
    persona: str = "retail",
    judgment_mode: str = "follow",
    use_llm: bool = False,
    rumor_sensitivity: float = 1.0,
    risk_appetite: float = 1.0,
) -> CommonBotCohortConfig:
    return CommonBotCohortConfig(
        cohort_id=cohort_id,
        bot_id=bot_id or f"commonbot:{cohort_id}",
        account_id=account_id,
        use_llm=use_llm,
        is_insider=False,
        rumor_sensitivity=rumor_sensitivity,
        risk_appetite=risk_appetite,
        llm_preference=0.0,
        persona=persona,
        judgment_mode=judgment_mode,
    )


def make_runner(
    cohorts: Sequence[CommonBotCohortConfig],
    *,
    broadcaster: Any = None,
) -> tuple[SqliteEventStore, NewsService, CommonBotEmergencyRunner]:
    store = SqliteEventStore()
    news = NewsService(store)
    runner = CommonBotEmergencyRunner(
        news=news,
        event_store=store,
        cohorts=list(cohorts),
        broadcaster=broadcaster,
    )
    return store, news, runner


def make_engine(
    *,
    runner: Any = None,
    broadcaster: Any = None,
) -> tuple[SqliteEventStore, NewsService, NewsTickEngine]:
    store = SqliteEventStore()
    news = NewsService(store)
    engine = NewsTickEngine(
        store,
        news,
        broadcaster=broadcaster,
        small_news_interval_seconds=10**9,
        chain_interval_seconds=10**9,
    )
    engine._last_small_news_at = EPOCH + timedelta(days=3650)
    engine._last_chain_at = EPOCH + timedelta(days=3650)
    if runner is not None:
        engine._commonbot_emergency_runner = runner
    return store, news, engine


def run_tick(engine: NewsTickEngine, room: str, at: datetime, *, limit: int = 50) -> Dict[str, Any]:
    with in_room(room):
        return asyncio.run(engine.tick(now=at, limit=limit))


def deliver(
    news: NewsService,
    room: str,
    variant_id: str,
    to_player_id: str,
    *,
    from_actor_id: str = "system",
    reason: str = "PAID_PROMOTION",
    at: Optional[datetime] = None,
) -> Any:
    with in_room(room):
        delivery_id, event = news.deliver_variant(
            variant_id=variant_id,
            to_player_id=to_player_id,
            from_actor_id=from_actor_id,
            visibility_level="NORMAL",
            delivery_reason=reason,
            now=at or EPOCH,
        )
    assert event is not None, f"delivery not created for {variant_id} -> {to_player_id}"
    return event


def react_delivery(runner: CommonBotEmergencyRunner, room: str, delivery_event: Any) -> List[Any]:
    with in_room(room):
        return asyncio.run(runner.react_to_delivery(delivery_event=delivery_event))


def variant_for_card(room: str, card_id: str) -> str:
    with in_room(room):
        rows = get_connection().execute(
            "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL "
            "ORDER BY rowid ASC",
            (card_id,),
        ).fetchall()
    assert rows, f"no runtime variant for card {card_id}"
    return str(rows[0]["variant_id"])


def query(room: str, sql: str, params: Iterable[Any] = ()) -> List[Dict[str, Any]]:
    with in_room(room):
        rows = get_connection().execute(sql, tuple(params)).fetchall()
    return [dict(row) for row in rows]


def count(room: str, sql: str, params: Iterable[Any] = ()) -> int:
    rows = query(room, sql, params)
    return int(next(iter(rows[0].values()))) if rows else 0


def orders_for(room: str, account_id: str) -> List[Dict[str, Any]]:
    return query(
        room,
        "SELECT order_id, account_id, symbol, side, order_type, price, quantity_remaining, status "
        "FROM orders WHERE account_id = ? ORDER BY rowid ASC",
        (str(account_id).lower(),),
    )


def trades_for(room: str, symbol: str) -> List[Dict[str, Any]]:
    rows = query(
        room,
        "SELECT trade_id, symbol, price, quantity, occurred_at, event_id FROM market_trades "
        "WHERE symbol = ? ORDER BY trade_id ASC",
        (symbol,),
    )
    # Exclude the zero-quantity genesis anchor rows.
    return [row for row in rows if float(row["quantity"]) > 0]


def startup_events(room: str, event_type_prefix: str) -> List[Dict[str, Any]]:
    rows = query(
        room,
        "SELECT event_id, event_type, occurred_at, payload_json FROM events "
        "WHERE event_type LIKE ? ORDER BY rowid ASC",
        (f"{event_type_prefix}%",),
    )
    for row in rows:
        try:
            row["payload"] = json.loads(row.get("payload_json") or "{}")
        except Exception:
            row["payload"] = {}
    return rows


def latest_trace(room: str, **filters: Any) -> Optional[Dict[str, Any]]:
    from ifrontier.services import market_reaction_trace as trace_service

    with in_room(room):
        return trace_service.latest_trace(**filters)


def list_traces(room: str, **filters: Any) -> List[Dict[str, Any]]:
    from ifrontier.services import market_reaction_trace as trace_service

    with in_room(room):
        return trace_service.list_traces(**filters)


def list_issuances(room: str, **filters: Any) -> List[Dict[str, Any]]:
    from ifrontier.services import system_guidance as guidance_service

    with in_room(room):
        return guidance_service.list_guidance_issuances(**filters)


def guidance_remaining(room: str, issuance: Dict[str, Any], account_id: str) -> int:
    from ifrontier.services import system_guidance as guidance_service

    with in_room(room):
        return guidance_service.guidance_remaining(issuance, account_id)


def public_observation(room: str, variant_id: str) -> Optional[Dict[str, Any]]:
    from ifrontier.services import system_guidance as guidance_service

    with in_room(room):
        return guidance_service.public_observation(variant_id)


__all__ = [
    "DEFAULT_SYMBOLS",
    "EPOCH",
    "WorldEnv",
    "card",
    "cohort",
    "count",
    "deliver",
    "in_room",
    "iso",
    "latest_trace",
    "list_issuances",
    "list_traces",
    "make_account",
    "make_engine",
    "make_runner",
    "orders_for",
    "package",
    "prepare_room",
    "public_observation",
    "query",
    "react_delivery",
    "run_tick",
    "setup_market",
    "t",
    "trades_for",
    "variant_for_card",
    "guidance_remaining",
]
