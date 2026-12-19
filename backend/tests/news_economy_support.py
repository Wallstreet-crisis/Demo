"""Isolated, real-ledger test harness for M3 cash promotion/suppression.

Every test gets a fresh temporary room SQLite file and its own FastAPI app
mounted from the production ``news_economy_api.router`` + authz middleware.
No default room / real save is touched; auth is required with a random secret
and real ``/auth/claim`` tokens; the room clock is controlled through
``IF_GAME_NOW_UTC`` so HTTP handlers and direct service calls agree.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterable, Optional
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ifrontier.app import news_economy_api, room_engine
from ifrontier.app.authz import AuthzMiddleware, router as authz_router
from ifrontier.infra.sqlite import db as db_module
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_delivery as nd_db
from ifrontier.infra.sqlite import news_economy as econ_db
from ifrontier.infra.sqlite import schema
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services import news_promotion, news_suppression
from ifrontier.services.news import NewsService

DEFAULT_ACTORS = ("user:alice", "user:bob", "user:carol", "user:dave")
DEFAULT_CASH = 100_000.0
DEFAULT_NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)

ECONOMY_ENV_KEYS = (
    "IF_NEWS_PROMOTION_PRICE_PER_DELIVERY",
    "IF_NEWS_PROMOTE_FIRST_DELAY_MIN",
    "IF_NEWS_PROMOTE_FIRST_DELAY_MAX",
    "IF_NEWS_PROMOTE_BATCH_INTERVAL_MIN",
    "IF_NEWS_PROMOTE_BATCH_INTERVAL_MAX",
    "IF_NEWS_PROMOTE_BATCHES",
    "IF_NEWS_PROMOTE_MAX_RECIPIENTS",
    "IF_NEWS_SUPPRESSION_BLOCKED_PROMO_FEE_RATIO",
    "IF_NEWS_SUPPRESSION_DEFAULT_TTL_SECONDS",
    "IF_NEWS_SUPPRESSION_MAX_TTL_SECONDS",
    "IF_NEWS_ECONOMY_QUOTE_TTL_SECONDS",
)


def build_test_app() -> FastAPI:
    app = FastAPI()

    @app.middleware("http")
    async def _room_context(request, call_next):
        room = request.headers.get("X-Room-Id", "default") or "default"
        token = room_id_var.set(room)
        try:
            return await call_next(request)
        finally:
            room_id_var.reset(token)

    app.add_middleware(AuthzMiddleware)
    app.include_router(authz_router)
    app.include_router(news_economy_api.router)
    return app


def _claim_token(client: TestClient, room: str, actor: str) -> str:
    resp = client.post("/auth/claim", json={"actor_id": actor}, headers={"X-Room-Id": room})
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


def _ensure_time_schema_best_effort() -> None:
    """When time-core's news_time module is present, ensure its table exists so
    acceptance's enqueue can succeed; service tests still drive send directly."""
    for module_name in ("ifrontier.infra.sqlite.news_time", "ifrontier.services.news_time"):
        try:
            module = __import__(module_name, fromlist=["ensure_schema"])
        except Exception:
            continue
        for name in ("ensure_schema", "ensure_news_time_schema"):
            fn = getattr(module, name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
                return


def set_economy_env(monkeypatch, **values: Any) -> None:
    """Set M3 env values by short name or full name (None deletes)."""
    mapping = {
        "price": "IF_NEWS_PROMOTION_PRICE_PER_DELIVERY",
        "first_min": "IF_NEWS_PROMOTE_FIRST_DELAY_MIN",
        "first_max": "IF_NEWS_PROMOTE_FIRST_DELAY_MAX",
        "interval_min": "IF_NEWS_PROMOTE_BATCH_INTERVAL_MIN",
        "interval_max": "IF_NEWS_PROMOTE_BATCH_INTERVAL_MAX",
        "batches": "IF_NEWS_PROMOTE_BATCHES",
        "max_recipients": "IF_NEWS_PROMOTE_MAX_RECIPIENTS",
        "fee_ratio": "IF_NEWS_SUPPRESSION_BLOCKED_PROMO_FEE_RATIO",
        "suppression_ttl": "IF_NEWS_SUPPRESSION_DEFAULT_TTL_SECONDS",
        "suppression_max_ttl": "IF_NEWS_SUPPRESSION_MAX_TTL_SECONDS",
        "quote_ttl": "IF_NEWS_ECONOMY_QUOTE_TTL_SECONDS",
    }
    for key, value in values.items():
        env_key = mapping.get(key, key)
        if value is None:
            monkeypatch.delenv(env_key, raising=False)
        else:
            monkeypatch.setenv(env_key, str(value))


def use_default_economy_env(monkeypatch) -> None:
    """Clear all M3 env overrides so code defaults apply (5, 6/10, 12/20, 3, .25)."""
    for key in ECONOMY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def economy_env(tmp_path, monkeypatch):
    room = f"ne-{uuid4().hex[:10]}"
    monkeypatch.setattr(db_module, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(tmp_path / "global_studio.db"))
    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"ne-secret-{uuid4().hex}")
    monkeypatch.delenv("IF_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "0")
    monkeypatch.setenv("IF_GAME_EPOCH_UTC", DEFAULT_NOW.isoformat())
    monkeypatch.setenv("IF_GAME_NOW_UTC", DEFAULT_NOW.isoformat())
    for key in ECONOMY_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    token = room_id_var.set(room)
    try:
        schema.init_schema()
        nd_db.ensure_schema()
        econ_db.ensure_schema()
        econ_db.ensure_system_accounts()
        _ensure_time_schema_best_effort()
        for actor in DEFAULT_ACTORS:
            create_account(actor, owner_type="user", initial_cash=DEFAULT_CASH)
            news_db.create_user(actor)
    finally:
        room_id_var.reset(token)

    client = TestClient(build_test_app())
    base_headers = {"X-Room-Id": room}
    tokens = {actor: _claim_token(client, room, actor) for actor in DEFAULT_ACTORS}

    def auth(actor: str, *, key: Optional[str] = None) -> Dict[str, str]:
        headers = {**base_headers, "X-Player-Token": tokens[actor]}
        if key is not None:
            headers["Idempotency-Key"] = key
        return headers

    def new_client() -> TestClient:
        return TestClient(build_test_app())

    def service() -> NewsService:
        return NewsService(SqliteEventStore())

    def now() -> datetime:
        from ifrontier.services.game_time import economic_now

        return economic_now()

    def set_now(dt: Any) -> datetime:
        parsed = dt if isinstance(dt, datetime) else datetime.fromisoformat(str(dt).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        parsed = parsed.astimezone(timezone.utc)
        monkeypatch.setenv("IF_GAME_NOW_UTC", parsed.isoformat())
        return parsed

    def advance(seconds: float) -> datetime:
        return set_now(now() + timedelta(seconds=float(seconds)))

    @contextmanager
    def use_room():
        token_here = room_id_var.set(room)
        try:
            yield
        finally:
            room_id_var.reset(token_here)

    # Keep the room context active so direct services/DB assertions work in
    # the test body; HTTP handlers set/reset their own context from X-Room-Id.
    token = room_id_var.set(room)
    try:
        yield SimpleNamespace(
            room=room,
            tmp_path=tmp_path,
            client=client,
            base_headers=base_headers,
            tokens=tokens,
            auth=auth,
            new_client=new_client,
            service=service,
            now=now,
            set_now=set_now,
            advance=advance,
            use_room=use_room,
            get_connection=get_connection,
        )
    finally:
        try:
            client.close()
        finally:
            close_connection(room)
            room_id_var.reset(token)


def create_root_news(
    svc: NewsService,
    *,
    owner: str,
    text: str,
    symbols: Iterable[str] = ("BLUEGOLD",),
    kind: str = "RUMOR",
    deliver_to: Iterable[str] = (),
    tags: Iterable[str] = ("test",),
    grant_ownership: bool = True,
) -> tuple[str, str]:
    """Create a private card + root version readable by ``deliver_to``."""
    card_id, _ = svc.create_card(
        kind=kind,
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"kind": kind, "direction": "UP", "secret_truth": "HIDDEN-TRUTH-MARKER"},
        symbols=list(symbols),
        tags=list(tags),
        actor_id=owner,
    )
    root_id, _ = svc.emit_variant(card_id=card_id, author_id=owner, text=text)
    if grant_ownership:
        svc.grant_ownership(card_id=card_id, to_user_id=owner, granter_id="system")
    for recipient in deliver_to:
        svc.deliver_variant(
            variant_id=root_id,
            to_player_id=recipient,
            from_actor_id=owner,
            visibility_level="NORMAL",
            delivery_reason="PAID_PROMOTION",
        )
    return card_id, root_id


def deliver(svc: NewsService, variant_id: str, recipient: str, *, sender: str = "user:alice", reason: str = "PAID_PROMOTION") -> str:
    delivery_id, _ = svc.deliver_variant(
        variant_id=variant_id,
        to_player_id=recipient,
        from_actor_id=sender,
        visibility_level="NORMAL",
        delivery_reason=reason,
    )
    return str(delivery_id or "")


def follow(follower: str, followee: str) -> None:
    news_db.follow(follower, followee)


def cash(actor: str) -> float:
    return float(get_snapshot(actor).cash)


def count_rows(sql: str, params: tuple = ()) -> int:
    row = get_connection().execute(sql, params).fetchone()
    return int(row[0]) if row is not None else 0


def total_cash() -> float:
    row = get_connection().execute("SELECT COALESCE(SUM(cash), 0) FROM accounts").fetchone()
    return float(row[0])


def balance_summary() -> Dict[str, Any]:
    """Cash/escrow/revenue and internal movement totals for conservation checks."""
    econ_db.ensure_system_accounts()
    row = get_connection().execute(
        "SELECT COALESCE(SUM(cash), 0) FROM accounts WHERE account_id NOT LIKE 'system:%'"
    ).fetchone()
    systems = {r["account_id"]: float(r["cash"]) for r in econ_db.get_system_accounts()}
    return {
        "player_cash": float(row[0]),
        "escrow": systems.get(econ_db.SYSTEM_PROMO_ESCROW, 0.0)
        + systems.get(econ_db.SYSTEM_SUPPRESSION_ESCROW, 0.0),
        "revenue": systems.get(econ_db.SYSTEM_REVENUE, 0.0),
        "total": total_cash(),
        "systems": systems,
        "reconcile": econ_db.reconcile_economy(),
    }


def send_due(env: Any, now: Any = None) -> Dict[str, Any]:
    return news_promotion.send_due_batches(now=env.now() if now is None else now)


def release_expired(env: Any, now: Any = None) -> Dict[str, Any]:
    return news_suppression.release_expired(now=env.now() if now is None else now)
