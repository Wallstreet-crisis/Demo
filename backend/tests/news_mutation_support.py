"""Isolated test harness for the news mutation / patch / robot-boundary tests.

Every test gets its own temporary room SQLite file.  The fixture explicitly
redirects ``db._get_db_path`` and ``IF_ROOM_DATA_ROOT`` / ``IF_GLOBAL_STUDIO_DB``
to ``tmp_path`` and never touches the real ``backend/data`` save.  The app is
built from the mutation router + authz router only, so these tests do not
depend on the legacy giant ``api.py`` routes (whose wiring is handed to lead).
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Dict, Iterable, Optional
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ifrontier.app import news_mutation_api, room_engine
from ifrontier.app.authz import AuthzMiddleware, router as authz_router
from ifrontier.infra.sqlite import db as db_module
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_mutation as news_mutation_db
from ifrontier.infra.sqlite import schema
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account
from ifrontier.services.news import NewsService

DEFAULT_ACTORS = ("user:alice", "user:bob", "user:carol", "user:dave")
DEFAULT_CASH = 100_000.0

_PRICING_ENV_KEYS = (
    "IF_NEWS_MUTATION_FIRST_CHAR_CASH",
    "IF_NEWS_MUTATION_GROWTH_RATIO",
    "IF_NEWS_MUTATION_QUOTE_TTL_SECONDS",
    "IF_NEWS_MUTATION_MAX_UNITS",
    "IF_NEWS_MUTATION_MAX_TOTAL_UNITS",
    "IF_NEWS_MUTATION_MAX_TEXT_UNITS",
    "IF_NEWS_INSPECTION_FIRST_CHAR_CASH",
    "IF_NEWS_INSPECTION_GROWTH_RATIO",
    "IF_NEWS_MUTATE_CASH_PER_CHAR",
    "IF_NEWS_PATCH_MAX_WINDOW_UNITS",
)

DEFAULT_PRICING = {
    "IF_NEWS_MUTATION_FIRST_CHAR_CASH": "1.0",
    "IF_NEWS_MUTATION_GROWTH_RATIO": "2.0",
    # Historical tests keep the old 1.0/2.0 inspection schedule explicitly
    # (it used to fall back to mutation rates); new-default tests unset all
    # pricing env to exercise the code defaults 0.10/1.10 and 0.05/1.08.
    "IF_NEWS_INSPECTION_FIRST_CHAR_CASH": "1.0",
    "IF_NEWS_INSPECTION_GROWTH_RATIO": "2.0",
    "IF_NEWS_MUTATION_QUOTE_TTL_SECONDS": "120",
    "IF_NEWS_PATCH_MAX_WINDOW_UNITS": "32",
}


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
    app.include_router(news_mutation_api.router)
    return app


def _claim_token(client: TestClient, room: str, actor: str) -> str:
    resp = client.post("/auth/claim", json={"actor_id": actor}, headers={"X-Room-Id": room})
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


@pytest.fixture
def mutation_env(tmp_path, monkeypatch):
    """Temporary room with authenticated players and the mutation router."""
    room = f"nm-{uuid4().hex[:10]}"
    monkeypatch.setattr(db_module, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(tmp_path / "global_studio.db"))
    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"nm-secret-{uuid4().hex}")
    monkeypatch.delenv("IF_ADMIN_TOKEN", raising=False)
    for key in _PRICING_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key, value in DEFAULT_PRICING.items():
        monkeypatch.setenv(key, value)

    token = room_id_var.set(room)
    try:
        schema.init_schema()
        news_mutation_db.ensure_schema()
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

    @contextmanager
    def use_room():
        token_here = room_id_var.set(room)
        try:
            yield
        finally:
            room_id_var.reset(token_here)

    # Keep the room context active so service-level assertions can read the DB
    # directly in the test body.  Request handlers set/reset their own context.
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
            use_room=use_room,
            get_connection=get_connection,
        )
    finally:
        try:
            client.close()
        finally:
            close_connection(room)
            room_id_var.reset(token)


def set_pricing(monkeypatch, **values: Any) -> None:
    """Set pricing env values for one test (keys are full env names or short)."""
    mapping = {
        "p": "IF_NEWS_MUTATION_FIRST_CHAR_CASH",
        "r": "IF_NEWS_MUTATION_GROWTH_RATIO",
        "inspect_p": "IF_NEWS_INSPECTION_FIRST_CHAR_CASH",
        "inspect_r": "IF_NEWS_INSPECTION_GROWTH_RATIO",
        "ttl": "IF_NEWS_MUTATION_QUOTE_TTL_SECONDS",
        "max_units": "IF_NEWS_MUTATION_MAX_UNITS",
        "max_total": "IF_NEWS_MUTATION_MAX_TOTAL_UNITS",
        "max_text": "IF_NEWS_MUTATION_MAX_TEXT_UNITS",
        "max_window": "IF_NEWS_PATCH_MAX_WINDOW_UNITS",
    }
    for key, value in values.items():
        env_key = mapping.get(key, key)
        if value is None:
            monkeypatch.delenv(env_key, raising=False)
        else:
            monkeypatch.setenv(env_key, str(value))


def use_code_default_pricing(monkeypatch) -> None:
    """Clear all pricing env overrides so the actual code defaults apply."""
    for key in _PRICING_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def create_root_news(
    svc: NewsService,
    *,
    owner: str,
    text: str,
    symbols: Iterable[str] = ("BLUEGOLD",),
    kind: str = "RUMOR",
    truth_payload: Optional[Dict[str, Any]] = None,
    deliver_to: Iterable[str] = (),
    tags: Iterable[str] = ("test",),
    grant_ownership: bool = True,
    visible_claim: Optional[Dict[str, Any]] = None,
) -> tuple[str, str]:
    """Create a private card + root version readable by ``deliver_to``.

    ``owner`` is the card publisher and root author; ownership is granted to
    the owner unless disabled.  Deliveries are private (``PAID_PROMOTION``) -
    never broadcast - so only the listed recipients may read the version.
    """
    card_id, _ = svc.create_card(
        kind=kind,
        image_anchor_id=None,
        image_uri=None,
        truth_payload=truth_payload or {"kind": kind, "direction": "UP", "secret_truth": "HIDDEN-TRUTH-MARKER"},
        symbols=list(symbols),
        tags=list(tags),
        actor_id=owner,
    )
    root_id, _ = svc.emit_variant(
        card_id=card_id,
        author_id=owner,
        text=text,
        visible_claim=visible_claim,
    )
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


def cash(actor: str) -> float:
    from ifrontier.infra.sqlite.ledger import get_snapshot

    return float(get_snapshot(actor).cash)


def count_rows(sql: str, params: tuple = ()) -> int:
    row = get_connection().execute(sql, params).fetchone()
    return int(row[0]) if row is not None else 0
