"""Shared fixtures and helpers for the P1 world-fact test modules."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite import companies, db
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import world_facts as world_facts_db
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.infra.sqlite.securities import get_security, upsert_security
from ifrontier.services import scenario_rules, world_facts
from ifrontier.services.company_facts import (
    SOURCE_CONFIRMED_WORLD_EVENT as COMPANY_SOURCE_WORLD_EVENT,
    record_company_fact,
)
from ifrontier.services.contracts import ContractService
from ifrontier.services.matching import submit_limit_order
from ifrontier.services.news import NewsService
from ifrontier.services.news_tick import NewsTickEngine, SCENARIO_SETTLED_EVENT

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
USERS = ("user:alice", "user:bob", "user:secretary:no-access", "bot:ret:1")

ACCIDENT_KEY = "world:port:harbor-7:accident"
BACKUP_KEY = "world:port:harbor-7:backup-capacity:AAA"
HALT_CARD = "scn:aaa:production-halt"
BACKUP_CARD = "scn:aaa:backup-continuation"
OLD_CARD = "scn:aaa:legacy-order"
PUBLIC_CARD = "scn:aaa:public-confirmation"
PROBE_CARD = "scn:aaa:future-probe"
HALT_TEXT = "AAA halts production at Harbor 7 after the accident."
HALT_AVERTED_TEXT = "AAA confirms that the planned production halt is called off."
BACKUP_TEXT = "AAA secures backup capacity and continues operating."
OLD_TEXT = "AAA ships its first order from Harbor 7."
PUBLIC_TEXT = "Harbor 7 accident is confirmed in a public report."
PROBE_TEXT = "A report that can only run after the accident occurred."
ACCIDENT_SUMMARY = "Harbor 7 accident disrupts port operations"
BACKUP_SUMMARY = "AAA secures backup capacity under a settled contract"
INTERNAL_ACCIDENT_MARKER = "ACCIDENT_INTERNAL_7f3a"
INTERNAL_BACKUP_MARKER = "BACKUP_INTERNAL_4c2e"


def _t(seconds: int) -> datetime:
    return NOW + timedelta(seconds=seconds)


def _offline_bot_decision(**kwargs):
    """Offline common-bot stub: records a HOLD decision, never trades."""
    decision = EventEnvelopeJson(
        event_id=uuid4(),
        event_type=str(EventType.AI_COMMONBOT_DECISION),
        occurred_at=NOW,
        correlation_id=kwargs.get("correlation_id"),
        actor={"agent_id": kwargs.get("bot_id")},
        payload={
            "bot_id": kwargs.get("bot_id"),
            "symbol": kwargs.get("symbol"),
            "action": "HOLD",
        },
    )
    return decision, None


@contextmanager
def _isolated_room(tmp_path, monkeypatch, label):
    room = f"world-facts-{label}-{uuid4().hex[:8]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setenv("IF_GAME_NOW_UTC", NOW.isoformat())
    monkeypatch.setattr(
        "ifrontier.services.commonbot._llm_decide_from_news", lambda **kwargs: None
    )
    monkeypatch.setattr(
        "ifrontier.services.commonbot_emergency.run_commonbot_for_earnings",
        _offline_bot_decision,
    )
    token = room_id_var.set(room)
    try:
        init_schema()
        for user_id in USERS:
            news_db.create_user(user_id)
        upsert_security(symbol="AAA", sector="TECH", status="TRADABLE", seed_price=10.0)
        yield room
    finally:
        close_connection(room)
        room_id_var.reset(token)


def _engine() -> tuple[SqliteEventStore, NewsService, NewsTickEngine]:
    store = SqliteEventStore()
    news = NewsService(store)
    engine = NewsTickEngine(
        store, news, small_news_interval_seconds=10**9, chain_interval_seconds=10**9
    )
    engine._last_small_news_at = _t(10**9)
    engine._last_chain_at = _t(10**9)
    return store, news, engine


def _tick(engine: NewsTickEngine, at: datetime, limit: int = 20) -> dict:
    return asyncio.run(engine.tick(now=at, limit=limit))


def _count(sql: str, params: tuple = ()) -> int:
    row = get_connection().execute(sql, params).fetchone()
    return int(row[0]) if row is not None else 0


def _feed_texts() -> list[str]:
    return [str(row.text) for row in news_db.list_news(limit=500)]


def _card_texts(card_id: str) -> list[str]:
    rows = get_connection().execute(
        "SELECT text FROM news WHERE card_id = ? AND variant_id IS NOT NULL "
        "ORDER BY rowid ASC",
        (card_id,),
    ).fetchall()
    return [str(row["text"]) for row in rows]


def _plot_events(candidate_id: str) -> list[dict]:
    rows = get_connection().execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND json_extract(payload_json, '$.candidate_id') = ? ORDER BY rowid ASC",
        (world_facts.PLOT_OUTCOME_EVENT, candidate_id),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def _settled_events(card_id: str) -> int:
    return _count(
        "SELECT COUNT(*) FROM events WHERE event_type = ? "
        "AND json_extract(payload_json, '$.card_id') = ?",
        (SCENARIO_SETTLED_EVENT, card_id),
    )


def _activity_snapshot() -> dict:
    """Ledger/contract/market rows that a narrative plot must never invent."""
    conn = get_connection()
    return {
        "contracts": int(conn.execute("SELECT COUNT(*) FROM contracts").fetchone()[0]),
        "ledger": int(
            conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0]
        ),
        "trades": int(
            conn.execute("SELECT COUNT(*) FROM market_trades").fetchone()[0]
        ),
        "accounts": int(conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]),
        "positions": int(
            conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]
        ),
        "cash": round(
            float(conn.execute("SELECT COALESCE(SUM(cash),0) FROM accounts").fetchone()[0]),
            6,
        ),
    }


def _market_rows() -> list[tuple]:
    rows = get_connection().execute(
        "SELECT event_id, price, quantity, occurred_at FROM market_trades "
        "WHERE symbol = 'AAA' ORDER BY trade_id ASC"
    ).fetchall()
    return [
        (str(r["event_id"]), float(r["price"]), float(r["quantity"]), str(r["occurred_at"]))
        for r in rows
    ]


def _card(
    card_id: str,
    *,
    scheduled_at: datetime,
    world_v1: dict | None = None,
    text: str = "scenario text",
    failure_outcome: dict | None = None,
    kind: str = "WORLD_EVENT",
) -> str:
    news_db.save_news(
        card_id=card_id,
        kind=kind,
        publisher_id="system",
        text=text,
        symbols=["AAA"],
        tags=["scenario"],
        activation_prob=1.0,
        scheduled_at=scheduled_at.astimezone(timezone.utc).isoformat(),
        success_criteria={"world_v1": world_v1} if world_v1 is not None else {},
        failure_outcome=failure_outcome,
        scenario_id=f"scenario:{card_id}",
    )
    return card_id


def _halt_world(accident_key: str = ACCIDENT_KEY, backup_key: str = BACKUP_KEY) -> dict:
    return {
        "world_fact": {"fact_key": accident_key, "status": ["OCCURRED"]},
        "excludes_world_fact": {"fact_key": backup_key, "status": ["OCCURRED"]},
        "company_state": {"symbol": "AAA", "state": "OPERATING"},
    }


def _backup_world(accident_key: str = ACCIDENT_KEY, backup_key: str = BACKUP_KEY) -> dict:
    return {
        "world_fact": [
            {"fact_key": accident_key, "status": ["OCCURRED"]},
            {"fact_key": backup_key, "status": ["OCCURRED"]},
        ],
        "company_state": {"symbol": "AAA", "state": "OPERATING"},
    }


def _fact_occurred(fact_key: str) -> dict:
    return {"type": "fact_occurred", "fact_key": fact_key}


def _fact_not_occurred(fact_key: str) -> dict:
    return {"type": "fact_not_occurred", "fact_key": fact_key}


def _company_operating() -> dict:
    return {
        "type": "company_state",
        "symbol": "AAA",
        "states": ["OPERATING", "DISTRESSED"],
    }


def _record_accident(svc, *, occurred_at: datetime | None = None, now: datetime | None = None):
    occurred = occurred_at or _t(20)
    return svc.record_fact(
        ACCIDENT_KEY,
        kind="ACCIDENT",
        subject="port:harbor-7",
        occurred_at=occurred,
        scope=["port:harbor-7", "company:AAA"],
        attributes={"port": "harbor-7", "severity": "major"},
        evidence={"internal_marker": INTERNAL_ACCIDENT_MARKER, "report_source": "harbor-dispatch"},
        source_ref="host:accident:harbor-7",
        now=now or occurred + timedelta(seconds=1),
    )


def _publish_accident(svc, *, at: datetime | None = None, summary: str = ACCIDENT_SUMMARY):
    when = at or _t(100)
    return svc.publish_fact(ACCIDENT_KEY, disclosed_at=when, now=when, summary=summary)


def _settle_backup_contract() -> tuple[str, str]:
    """Create and settle a real contract for backup capacity; return its receipt."""
    create_account("user:aaa", owner_type="user", initial_cash=1000.0)
    create_account("user:logistics", owner_type="user", initial_cash=0.0)
    service = ContractService(SqliteEventStore())
    service._refresh_settlement_for_accounts = lambda account_ids: None
    contract_id = service.create_contract(
        kind="CUSTOM",
        title="Backup port capacity for AAA",
        terms={
            "transfers": [
                {
                    "from": "user:aaa",
                    "to": "user:logistics",
                    "asset_type": "CASH",
                    "symbol": "CASH",
                    "quantity": 5.0,
                }
            ]
        },
        parties=["user:aaa", "user:logistics"],
        required_signers=["user:aaa"],
        actor_id="user:aaa",
    )
    service.sign_contract(contract_id=contract_id, signer="user:aaa")
    service.activate_contract(contract_id=contract_id, actor_id="user:aaa")
    service.settle_contract(contract_id=contract_id, actor_id="user:aaa")
    row = get_connection().execute(
        "SELECT event_id FROM events WHERE contract_id = ? "
        "AND lower(event_type) LIKE '%settled%' ORDER BY rowid DESC LIMIT 1",
        (contract_id,),
    ).fetchone()
    assert row is not None, "settled contract receipt must exist"
    return contract_id, str(row["event_id"])


def _record_backup(
    svc, *, contract_id: str, settled_event_id: str, occurred_at: datetime, now: datetime
):
    return svc.record_fact(
        BACKUP_KEY,
        kind="CAPACITY",
        subject="company:AAA",
        occurred_at=occurred_at,
        scope=["company:AAA", "port:harbor-7"],
        attributes={"contract_id": contract_id, "capacity": "backup berth"},
        evidence={"receipt_event_id": settled_event_id, "internal_marker": INTERNAL_BACKUP_MARKER},
        source_type=world_facts.SOURCE_CONTRACT_RECEIPT,
        source_ref=settled_event_id,
        now=now,
    )


def _make_trades(last_price: float) -> None:
    """Two real matched prints on AAA: 10.0 then ``last_price``."""
    create_account("buyer", owner_type="user", initial_cash=100000.0)
    create_account("seller", owner_type="user", initial_cash=0.0)
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT INTO positions(account_id, symbol, quantity) VALUES ('seller', 'AAA', 100.0)"
        )
    for price in (10.0, last_price):
        submit_limit_order(account_id="seller", symbol="AAA", side="SELL", price=price, quantity=10.0)
        submit_limit_order(account_id="buyer", symbol="AAA", side="BUY", price=price, quantity=10.0)

__all__ = [
    "NOW", "USERS", "ACCIDENT_KEY", "BACKUP_KEY", "HALT_CARD", "BACKUP_CARD",
    "OLD_CARD", "PUBLIC_CARD", "PROBE_CARD", "HALT_TEXT", "HALT_AVERTED_TEXT",
    "BACKUP_TEXT", "OLD_TEXT", "PUBLIC_TEXT", "PROBE_TEXT", "ACCIDENT_SUMMARY",
    "BACKUP_SUMMARY", "INTERNAL_ACCIDENT_MARKER", "INTERNAL_BACKUP_MARKER",
    "_t", "_offline_bot_decision", "_isolated_room", "_engine", "_tick", "_count",
    "_feed_texts", "_card_texts", "_plot_events", "_settled_events",
    "_activity_snapshot", "_market_rows", "_card", "_halt_world", "_backup_world",
    "_fact_occurred", "_fact_not_occurred", "_company_operating",
    "_record_accident", "_publish_accident", "_settle_backup_contract",
    "_record_backup", "_make_trades",
]
