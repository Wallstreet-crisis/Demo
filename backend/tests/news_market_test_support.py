"""Isolated test harness for the black-market quote/purchase and inventory routes.

Every test runs against a throw-away SQLite room under ``tmp_path``.  The
production ``backend/data`` directory, the legacy default room database and the
root ``global_studio.db`` are never opened:

* ``IF_ROOM_DATA_ROOT`` is pointed at ``tmp_path`` (covers code paths that read
  the environment directly, e.g. ``room_meta``);
* ``db._get_db_path`` and the ``room_meta`` path helpers are patched;
* ``IF_GLOBAL_STUDIO_DB`` points at a temporary file;
* the HTTP app is a minimal FastAPI app carrying only the auth and market
  routers.  ``ifrontier.app.main`` (and its default-room lifespan) is not
  imported or started.

The app still runs the real ``AuthzMiddleware``, player session tokens, real
SQLite schema/ledger/event store, room metadata and the real services.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import room_engine, room_meta as room_meta_module  # noqa: E402
from ifrontier.app.authz import AuthzMiddleware, router as authz_router  # noqa: E402
from ifrontier.app.market_inventory_api import router as market_router  # noqa: E402
from ifrontier.app.room_meta import RoomGameSettings, create_or_update_room_meta  # noqa: E402
from ifrontier.infra.sqlite import db, news as news_db  # noqa: E402
from ifrontier.infra.sqlite.db import close_room_connections, room_id_var  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot  # noqa: E402
from ifrontier.infra.sqlite.schema import init_schema  # noqa: E402
from ifrontier.services.news import NewsService  # noqa: E402

BASE_NOW = "2026-12-18T00:00:00+00:00"


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


@dataclass
class MarketEnv:
    tmp_path: Path
    room: str
    base: Path
    app: FastAPI
    client: TestClient
    admin_token: str
    base_now: datetime = field(default_factory=lambda: datetime.fromisoformat(BASE_NOW))
    tokens: dict[str, str] = field(default_factory=dict)
    actors: dict[str, str] = field(default_factory=dict)

    # -- identity helpers -------------------------------------------------
    def actor(self, name: str) -> str:
        return self.actors[name]

    def token_headers(self, actor: str, *, key: str | None = None) -> dict[str, str]:
        headers = {"X-Room-Id": self.room, "X-Player-Token": self.tokens[actor]}
        if key is not None:
            headers["Idempotency-Key"] = key
        return headers

    def admin_headers(self, *, key: str | None = None) -> dict[str, str]:
        headers = {"X-Room-Id": self.room, "X-Admin-Token": self.admin_token}
        if key is not None:
            headers["Idempotency-Key"] = key
        return headers

    def add_actor(self, name: str, *, cash: float = 100_000.0) -> str:
        actor = f"user:market:{name}:{self.room[-6:]}"
        token = room_id_var.set(self.room)
        try:
            create_account(actor, owner_type="user", initial_cash=float(cash))
        finally:
            room_id_var.reset(token)
        resp = self.client.post(
            "/auth/claim",
            json={"actor_id": actor},
            headers={"X-Room-Id": self.room},
        )
        assert resp.status_code == 200, resp.text
        self.actors[name] = actor
        self.tokens[actor] = resp.json()["token"]
        return actor

    # -- HTTP conveniences ------------------------------------------------
    def get(self, path: str, *, actor: str | None = "alice", admin: bool = False, params: dict | None = None):
        headers = self.admin_headers() if admin else self.token_headers(self.actors[actor]) if actor else {"X-Room-Id": self.room}
        return self.client.get(path, headers=headers, params=params)

    def post(
        self,
        path: str,
        *,
        actor: str | None = "alice",
        admin: bool = False,
        body: dict | None = None,
        key: str | None = None,
        headers: dict | None = None,
    ):
        if admin:
            hdrs = self.admin_headers(key=key)
        elif actor is not None:
            hdrs = self.token_headers(self.actors[actor], key=key)
        else:
            hdrs = {"X-Room-Id": self.room}
        if headers:
            hdrs.update(headers)
        return self.client.post(path, headers=hdrs, json=body if body is not None else {})

    def set_room_store_items(self, items: list[dict[str, Any]], *, scenario_id: str | None = None) -> None:
        payload = [dict(item) for item in items]
        settings = RoomGameSettings(news_store_items=payload, scenario_id=scenario_id)
        create_or_update_room_meta(self.room, "host", name="market test room", game_settings=settings)

    def set_now(self, monkeypatch: pytest.MonkeyPatch, when: datetime | str) -> None:
        value = when.astimezone(timezone.utc).isoformat() if isinstance(when, datetime) else str(when)
        monkeypatch.setenv("IF_GAME_NOW_UTC", value)

    def advance_now(self, monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
        self.set_now(monkeypatch, self.base_now + timedelta(seconds=seconds))

    # -- real service access for direct service+ledger tests ---------------
    def news_service(self) -> NewsService:
        return NewsService(SqliteEventStore())

    def market_service(self, **kwargs: Any):
        from ifrontier.services.news_market import NewsMarketService

        return NewsMarketService(self.news_service(), event_store=SqliteEventStore(), **kwargs)

    def inventory_service(self, **kwargs: Any):
        from ifrontier.services.news_inventory import NewsInventoryService

        return NewsInventoryService(self.news_service(), event_store=SqliteEventStore(), **kwargs)

    def cash(self, name: str) -> float:
        return float(get_snapshot(self.actors[name]).cash)

    def create_offer(self, **overrides: Any) -> dict[str, Any]:
        """Create one explicit server quote (deterministic test fixture)."""
        defaults: dict[str, Any] = {
            "buyer_user_id": self.actors["alice"],
            "kind": "RUMOR",
            "source": "test",
            "delivery_mode": "IMMEDIATE",
            "price_cash": 1000.0,
            "text_template": "Server authored content for {symbol}.",
            "description": "server content",
            "symbols": [],
            "tags": ["test"],
            "rights": {},
            "stock_total": 1,
        }
        defaults.update(overrides)
        return self.market_service().create_offer(**defaults)

    def offer_id_from_catalog(self, *, actor: str = "alice", kind: str | None = None, **filters: Any) -> dict[str, Any]:
        resp = self.get("/news/market/catalog", actor=actor)
        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        if kind is not None:
            items = [it for it in items if str(it.get("kind")).upper() == kind.upper()]
        for key, value in filters.items():
            items = [it for it in items if it.get(key) == value]
        assert items, f"no catalog item matched kind={kind!r} filters={filters!r}"
        return items[0]


@pytest.fixture
def market_env(tmp_path, monkeypatch):
    base = tmp_path / "market-rooms"
    base.mkdir(parents=True, exist_ok=True)
    global_db = tmp_path / "global_studio.db"

    # 1) Hard isolation: nothing may reach backend/data or the root studio DB.
    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path / "room-data-root"))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(global_db))
    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"market-test-secret-{uuid4().hex}")
    admin_token = f"market-admin-{uuid4().hex}"
    monkeypatch.setenv("IF_ADMIN_TOKEN", admin_token)
    monkeypatch.delenv("IF_IDEMPOTENCY_CLAIM_LEASE_SECONDS", raising=False)
    for key in (
        "IF_GAME_TIME_ENABLED",
        "IF_GAME_EPOCH_UTC",
        "IF_SECONDS_PER_GAME_DAY",
        "IF_GAME_TIME_SPEED_MULTIPLIER",
        "IF_GAME_TIME_PAUSED",
        "IF_GAME_CLOCK_ANCHOR_REAL_UTC",
        "IF_GAME_CLOCK_ANCHOR_LOGICAL_UTC",
        "IF_GAME_CLOCK_ANCHOR_SPEED_MULTIPLIER",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "false")
    monkeypatch.setenv("IF_GAME_NOW_UTC", BASE_NOW)

    monkeypatch.setattr(db, "_get_db_path", lambda rid: base / f"room-{rid}.db")
    monkeypatch.setattr(room_meta_module, "get_room_meta_path", lambda rid: base / f"{rid}-meta.json")
    monkeypatch.setattr(room_meta_module, "get_rooms_dir", lambda: base)
    monkeypatch.setattr(room_meta_module, "get_legacy_db_path", lambda: base / "legacy.db")
    # The minimal app does not start room engines; keep any helper that asks
    # the manager from spinning up schedulers or touching other rooms.
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)

    room = f"market-{uuid4().hex[:10]}"
    token = room_id_var.set(room)
    try:
        init_schema()
    finally:
        room_id_var.reset(token)

    app = FastAPI()

    @app.middleware("http")
    async def _room_context(request, call_next):
        rid = request.headers.get("x-room-id") or room
        ctx = room_id_var.set(rid)
        try:
            return await call_next(request)
        finally:
            room_id_var.reset(ctx)

    app.include_router(authz_router)
    app.include_router(market_router)
    app.add_middleware(AuthzMiddleware)
    client = TestClient(app)

    env = MarketEnv(
        tmp_path=tmp_path,
        room=room,
        base=base,
        app=app,
        client=client,
        admin_token=admin_token,
    )

    ctx = room_id_var.set(room)
    try:
        env.add_actor("alice", cash=100_000.0)
        env.add_actor("bob", cash=100_000.0)
        env.add_actor("carol", cash=100_000.0)
        env.add_actor("dave", cash=100_000.0)
        yield env
    finally:
        try:
            client.close()
        except Exception:
            pass
        close_room_connections(room)
        room_id_var.reset(ctx)


__all__ = [
    "BASE_NOW",
    "MarketEnv",
    "market_env",
    "news_db",
]
