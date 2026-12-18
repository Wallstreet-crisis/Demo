"""Shared isolated fixtures for the P1.2/P1.3 tests.

Every test runs against a real SQLite file under ``tmp_path``.  The fixture
explicitly redirects the room DB path and room/global studio roots and stubs
the online common-bot model so nothing touches the real default database or the
network.  No test in the new modules imports old shared conftest state.
"""
from __future__ import annotations

import asyncio
import json
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = Path(__file__).resolve().parent
for _path in (str(SRC), str(TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite import companies, db
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import world_facts as wf_db
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.infra.sqlite.securities import upsert_security
from ifrontier.services import world_facts
from ifrontier.services.news import NewsService
from ifrontier.services.news_tick import NewsTickEngine

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
USERS = (
    "user:alice",
    "user:bob",
    "user:carol",
    "user:maint-1",
    "user:maint-2",
    "user:dispatcher",
    "user:insurer",
    "bot:ret:1",
)


def t(seconds: int) -> datetime:
    return NOW + timedelta(seconds=seconds)


def _offline_bot_decision(**kwargs):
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
def isolated_room(tmp_path, monkeypatch, label: str):
    room = f"plot-delivery-{label}-{uuid4().hex[:8]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(tmp_path / "global_studio.db"))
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
        upsert_security(symbol="BBB", sector="TECH", status="TRADABLE", seed_price=20.0)
        yield room
    finally:
        close_connection(room)
        room_id_var.reset(token)


def make_engine():
    store = SqliteEventStore()
    news = NewsService(store)
    engine = NewsTickEngine(
        store, news, small_news_interval_seconds=10**9, chain_interval_seconds=10**9
    )
    engine._last_small_news_at = t(10**9)
    engine._last_chain_at = t(10**9)
    return store, news, engine


def tick(engine: NewsTickEngine, at: datetime, limit: int = 20) -> dict:
    return asyncio.run(engine.tick(now=at, limit=limit))


def make_card(
    card_id: str,
    *,
    scheduled_at: datetime | None = None,
    kind: str = "RUMOR",
    text: str = "scenario text",
    symbols: list[str] | None = None,
    tags: list[str] | None = None,
    world_v1: dict | None = None,
    plot_candidate: dict | None = None,
    delivery_plan: dict | None = None,
    report_semantics: str | None = None,
    failure_outcome: dict | None = None,
    activation_prob: float = 1.0,
    parent_card_id: str | None = None,
) -> str:
    def _jsonable(value):
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc).isoformat()
        if isinstance(value, dict):
            return {k: _jsonable(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_jsonable(v) for v in value]
        return value

    success_criteria: dict = {}
    if world_v1 is not None:
        success_criteria["world_v1"] = _jsonable(world_v1)
    if plot_candidate is not None:
        success_criteria["plot_candidate"] = _jsonable(plot_candidate)
    if delivery_plan is not None:
        success_criteria["delivery_plan"] = _jsonable(delivery_plan)
    if report_semantics is not None:
        success_criteria["report_semantics"] = report_semantics
    news_db.save_news(
        card_id=card_id,
        kind=kind,
        publisher_id="system",
        text=text,
        symbols=symbols if symbols is not None else ["AAA"],
        tags=tags or ["scenario"],
        activation_prob=activation_prob,
        scheduled_at=scheduled_at.astimezone(timezone.utc).isoformat()
        if scheduled_at is not None
        else None,
        success_criteria=success_criteria,
        failure_outcome=_jsonable(failure_outcome) if failure_outcome is not None else None,
        scenario_id=f"scenario:{card_id}",
        parent_card_id=parent_card_id,
    )
    return card_id


def emit_material_card(news: NewsService, *, kind: str = "RUMOR", text: str = "material") -> tuple[str, str]:
    """Create a non-scenario card with one direct version and return ids."""
    card_id, _ = news.create_card(
        kind=kind,
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"claim": "material"},
        symbols=["AAA"],
        tags=["material"],
        actor_id="system",
        now=NOW,
    )
    variant_id, _ = news.emit_variant(
        card_id=card_id, author_id="system", text=text, now=NOW
    )
    return card_id, variant_id


def record_fact(
    svc,
    fact_key: str,
    *,
    occurred_at: datetime | None = None,
    now: datetime | None = None,
    kind: str = "EVENT",
    subject: str = "port:harbor-7",
    scope: list[str] | None = None,
    attributes: dict | None = None,
    evidence: dict | None = None,
):
    at = occurred_at or NOW
    return svc.record_fact(
        fact_key,
        kind=kind,
        subject=subject,
        occurred_at=at,
        scope=scope if scope is not None else ["port:harbor-7", "company:AAA"],
        attributes=attributes or {},
        evidence=evidence or {},
        source_ref=f"host:{fact_key}",
        now=now or at + timedelta(seconds=1),
    )


def publish_fact(svc, fact_key: str, *, at: datetime, summary: str = "World event report"):
    return svc.publish_fact(fact_key, disclosed_at=at, now=at, summary=summary)


def exit_company(symbol: str = "AAA", *, at: datetime | None = None, event_id: str | None = None):
    from ifrontier.services.company_facts import (
        SOURCE_CONFIRMED_WORLD_EVENT,
        record_company_fact,
    )

    occurred = at or NOW
    result = record_company_fact(
        event_id=event_id or f"world:{symbol.lower()}:exit",
        source_type=SOURCE_CONFIRMED_WORLD_EVENT,
        company_id=f"issuer:{symbol}",
        symbol=symbol,
        state="EXITED",
        occurred_at=occurred,
        reason="Confirmed exit after bankruptcy/liquidation",
        evidence={"receipt": f"exit:{symbol}"},
        now=occurred,
    )
    assert result.applied is True
    return result


def count(sql: str, params: tuple = ()) -> int:
    row = get_connection().execute(sql, params).fetchone()
    return int(row[0]) if row is not None else 0


def events(event_type: str) -> list[dict]:
    rows = get_connection().execute(
        "SELECT event_id, event_type, occurred_at, correlation_id, payload_json "
        "FROM events WHERE event_type = ? ORDER BY rowid ASC",
        (event_type,),
    ).fetchall()
    return [
        {
            "event_id": row["event_id"],
            "occurred_at": row["occurred_at"],
            "correlation_id": row["correlation_id"],
            "payload": json.loads(row["payload_json"] or "{}"),
        }
        for row in rows
    ]


def card_texts(card_id: str) -> list[str]:
    rows = get_connection().execute(
        "SELECT text FROM news WHERE card_id = ? AND variant_id IS NOT NULL ORDER BY rowid ASC",
        (card_id,),
    ).fetchall()
    return [str(row["text"]) for row in rows]


def variant_texts(card_id: str) -> list[dict]:
    rows = get_connection().execute(
        "SELECT variant_id, text, author_id, parent_variant_id, mutation_depth, published_at "
        "FROM news WHERE card_id = ? AND variant_id IS NOT NULL ORDER BY rowid ASC",
        (card_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def feed_texts() -> list[str]:
    return [str(row.text) for row in news_db.list_news(limit=500)]


def plot_events(candidate_id: str) -> list[dict]:
    rows = get_connection().execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND json_extract(payload_json, '$.candidate_id') = ? ORDER BY rowid ASC",
        (world_facts.PLOT_OUTCOME_EVENT, candidate_id),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def scenario_events(event_type: str, card_id: str) -> list[dict]:
    rows = get_connection().execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND json_extract(payload_json, '$.card_id') = ? ORDER BY rowid ASC",
        (event_type, card_id),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def broadcasts(variant_id: str | None = None) -> list[dict]:
    rows = get_connection().execute(
        "SELECT event_id, occurred_at, payload_json FROM events WHERE event_type IN "
        "('news.broadcasted','EventType.NEWS_BROADCASTED') ORDER BY rowid ASC"
    ).fetchall()
    result = []
    for row in rows:
        payload = json.loads(row["payload_json"] or "{}")
        if variant_id is not None and str(payload.get("variant_id") or "") != str(variant_id):
            continue
        result.append(
            {
                "event_id": row["event_id"],
                "occurred_at": row["occurred_at"],
                "payload": payload,
            }
        )
    return result


def inbox_variant_ids(user_id: str) -> list[str]:
    return [str(item["variant_id"]) for item in news_db.list_inbox(user_id, limit=200)]


def delivery_rows() -> list[dict]:
    rows = get_connection().execute(
        "SELECT delivery_id, card_id, variant_id, to_player_id, from_actor_id, "
        "delivery_reason, visibility_level, delivered_at FROM news_deliveries ORDER BY rowid ASC"
    ).fetchall()
    return [dict(row) for row in rows]


def activity_snapshot() -> dict:
    conn = get_connection()
    return {
        "contracts": int(conn.execute("SELECT COUNT(*) FROM contracts").fetchone()[0]),
        "ledger": int(conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0]),
        "trades": int(conn.execute("SELECT COUNT(*) FROM market_trades").fetchone()[0]),
        "accounts": int(conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]),
        "positions": int(conn.execute("SELECT COUNT(*) FROM positions").fetchone()[0]),
    }


def company_state(symbol: str = "AAA") -> str | None:
    company = companies.current_company(symbol)
    return str(company["state"]) if company else None
