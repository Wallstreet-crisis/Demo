"""Isolated fixtures for the M2-B lifecycle / history / reader-context tests.

Every test gets its own temporary room SQLite file and a controllable room
clock (``IF_GAME_NOW_UTC``), real services (NewsService, WorldFactsService,
ContractService, matching, delivery receipts) and a FastAPI app carrying the
real authz middleware + the history router.  The real default save is never
touched; ``conftest.py``/``db_isolation_support.py`` remain the outer guard.
"""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ifrontier.app import history_api, room_engine
from ifrontier.app.authz import AuthzMiddleware, router as authz_router
from ifrontier.infra.sqlite import db as db_module
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_delivery as nd_db
from ifrontier.infra.sqlite import news_history as hist_db
from ifrontier.infra.sqlite import schema
from ifrontier.infra.sqlite import securities as securities_db
from ifrontier.infra.sqlite import world_plot_instances as wpi_db
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account
from ifrontier.services import contract_rules  # noqa: F401 - schema/side-effect parity
from ifrontier.services import matching
from ifrontier.services import news_delivery_runner
from ifrontier.services import world_facts
from ifrontier.services.contracts import ContractService
from ifrontier.services.news import NewsService

START = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)
PLAYERS = ("user:alice", "user:bob", "user:carol", "user:dave")
BOTS = ("bot:ret:1", "bot:ret:2", "bot:inst:1")
ALL_USERS = PLAYERS + BOTS

_ENV_KEYS_CLEARED = (
    "IF_NEWS_FLASH_WINDOW_SECONDS",
    "IF_NEWS_NATURAL_WINDOW_SECONDS",
    "IF_NEWS_READ_PROTECTION_SECONDS",
    "IF_NEWS_CHANGE_LOOKBACK_SECONDS",
    "IF_NEWS_TIMING_MODE",
    "IF_GAME_TIME_ENABLED",
    "IF_GAME_TIME_PAUSED",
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
    app.include_router(history_api.router)
    return app


def _claim_token(client: TestClient, room: str, actor: str) -> str:
    resp = client.post("/auth/claim", json={"actor_id": actor}, headers={"X-Room-Id": room})
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


@dataclass
class HistoryWorld:
    """One isolated room with real services, a controlled clock and real tokens."""

    room: str
    tmp_path: Any
    monkeypatch: Any
    now: datetime = field(default_factory=lambda: START)
    client: Optional[TestClient] = None
    tokens: dict[str, str] = field(default_factory=dict)
    auth_secret: str = ""
    _event_store: Optional[SqliteEventStore] = None

    # -- clock ---------------------------------------------------------------
    def set_now(self, value: datetime | str) -> datetime:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        self.now = dt.astimezone(timezone.utc)
        self.monkeypatch.setenv("IF_GAME_NOW_UTC", self.now.isoformat())
        return self.now

    def advance(self, seconds: float) -> datetime:
        return self.set_now(self.now + timedelta(seconds=float(seconds)))

    def at(self, seconds: float) -> datetime:
        return START + timedelta(seconds=float(seconds))

    def _sync_env(self) -> datetime:
        return self.set_now(self.now)

    def reactivate(self) -> None:
        """Re-point the process at this world after a nested room closed.

        ``monkeypatch`` only restores at test teardown, so a nested
        ``_isolated_history_world`` leaves its temp path/secret active until
        the caller explicitly switches back.
        """
        monkeypatch = self.monkeypatch
        monkeypatch.setattr(db_module, "_get_db_path", lambda rid: self.tmp_path / f"{rid}.db")
        monkeypatch.setenv("IF_AUTH_SECRET", self.auth_secret)
        monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(self.tmp_path))
        monkeypatch.setenv("IF_GAME_NOW_UTC", self.now.isoformat())

    # -- services ------------------------------------------------------------
    def event_store(self) -> SqliteEventStore:
        return SqliteEventStore()

    def news_service(self) -> NewsService:
        return NewsService(self.event_store())

    def facts_service(self) -> world_facts.WorldFactsService:
        return world_facts.WorldFactsService(
            event_store=self.event_store(), news_service=self.news_service()
        )

    # -- HTTP ----------------------------------------------------------------
    def auth(self, actor: str, *, key: Optional[str] = None) -> dict[str, str]:
        headers = {"X-Room-Id": self.room, "X-Player-Token": self.tokens[actor]}
        if key is not None:
            headers["Idempotency-Key"] = key
        return headers

    def get(self, path: str, actor: str, *, expect: int = 200, **params: Any) -> Any:
        assert self.client is not None
        resp = self.client.get(path, headers=self.auth(actor), params=params)
        assert resp.status_code == expect, f"{path} -> {resp.status_code}: {resp.text[:400]}"
        return resp.json() if expect == 200 else resp

    # -- news helpers --------------------------------------------------------
    def emit_card(
        self,
        owner: str = "user:alice",
        text: str = "新闻正文",
        *,
        kind: str = "RUMOR",
        symbols: Iterable[str] = ("AAA",),
        tags: Iterable[str] = ("test",),
        visible_claim: dict[str, Any] | None = None,
        at: datetime | None = None,
    ) -> tuple[str, str]:
        svc = self.news_service()
        when = at or self.now
        card_id, _ = svc.create_card(
            kind=kind,
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"kind": kind, "secret_truth": "HIDDEN-TRUTH-MARKER"},
            symbols=list(symbols),
            tags=list(tags),
            actor_id=owner,
            now=when,
        )
        variant_id, _ = svc.emit_variant(
            card_id=card_id,
            author_id=owner,
            text=text,
            visible_claim=visible_claim,
            now=when,
        )
        return card_id, variant_id

    def derive(
        self,
        parent_variant_id: str,
        author: str,
        text: str,
        *,
        visible_claim: dict[str, Any] | None = None,
        at: datetime | None = None,
    ) -> str:
        parent = news_db.get_variant(parent_variant_id)
        assert parent is not None
        variant_id, _ = self.news_service().emit_variant(
            card_id=str(parent["card_id"]),
            author_id=author,
            text=text,
            parent_variant_id=parent_variant_id,
            visible_claim=visible_claim,
            now=at or self.now,
        )
        return variant_id

    def deliver(
        self,
        variant_id: str,
        to: str,
        *,
        sender: str = "system",
        reason: str = "PAID_PROMOTION",
        visibility: str = "NORMAL",
        at: datetime | None = None,
    ) -> str:
        delivery_id, _ = self.news_service().deliver_variant(
            variant_id=variant_id,
            to_player_id=to,
            from_actor_id=sender,
            visibility_level=visibility,
            delivery_reason=reason,
            now=at or self.now,
        )
        return str(delivery_id or "")

    def receipt_deliver(
        self,
        variant_id: str,
        to: str,
        *,
        plan_id: str = "plan-history",
        step_id: str | None = None,
        sender: str = "system",
        reason: str = "PAID_PROMOTION",
        visibility: str = "NORMAL",
        effective_delay_seconds: int = 0,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        when = at or self.now
        return news_delivery_runner.deliver_targeted_recipient(
            plan_id=plan_id,
            step_id=step_id or f"step-{uuid.uuid4().hex[:10]}",
            channel="private",
            variant_id=variant_id,
            user_id=to,
            from_actor=sender,
            visibility=visibility,
            reason=reason,
            correlation_id=None,
            selection_source="test",
            produced_at=when,
            effective_delay_seconds=int(effective_delay_seconds),
            news_service=self.news_service(),
            now=when,
        )

    def broadcast(
        self,
        variant_id: str,
        *,
        actor: str = "system",
        channel: str = "GLOBAL_MANDATORY",
        visibility: str = "NORMAL",
        at: datetime | None = None,
    ) -> dict[str, Any]:
        count, _event, replayed = self.news_service().broadcast_variant_once(
            variant_id=variant_id,
            channel=channel,
            visibility_level=visibility,
            actor_id=actor,
            correlation_id=uuid.uuid4(),
            now=at or self.now,
        )
        return {"delivered": count, "replayed": replayed}

    # -- world fact helpers --------------------------------------------------
    def record_fact(
        self,
        fact_key: str,
        *,
        kind: str = "WORLD_EVENT",
        subject: str = "bank:harbor",
        occurred_at: datetime | None = None,
        scope: Iterable[str] = ("AAA",),
        attributes: dict[str, Any] | None = None,
        evidence: dict[str, Any] | None = None,
        corrects: bool = False,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        when = at or self.now
        result = self.facts_service().record_fact(
            fact_key,
            kind=kind,
            subject=subject,
            occurred_at=occurred_at or when,
            scope=list(scope),
            attributes=attributes or {},
            evidence=evidence or {"internal": "HIDDEN-INTERNAL-EVIDENCE"},
            source_ref=f"host:{fact_key}",
            corrects=corrects,
            now=when,
        )
        return result.__dict__ if hasattr(result, "__dict__") else {"result": result}

    def publish_fact(
        self,
        fact_key: str,
        *,
        at: datetime | None = None,
        summary: str | None = None,
        public_attributes: dict[str, Any] | None = None,
        relation: str | None = None,
        market_reference: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        when = at or self.now
        kwargs: dict[str, Any] = dict(
            fact_key=fact_key,
            relation=relation,
            disclosed_at=when,
            now=when,
            summary=summary,
            public_attributes=public_attributes or {},
            news_service=self.news_service(),
            event_store=self.event_store(),
        )
        if market_reference is not None:
            kwargs["market_reference"] = market_reference
        result = self.facts_service().publish_fact(**kwargs)
        return result.__dict__ if hasattr(result, "__dict__") else {"result": result}

    def retract_fact(
        self,
        fact_key: str,
        *,
        reason: str = "misreport",
        at: datetime | None = None,
        publish: bool = True,
        summary: str | None = None,
    ) -> dict[str, Any]:
        when = at or self.now
        self.facts_service().retract_fact(
            fact_key, reason=reason, source_ref=f"host:retract:{fact_key}", now=when
        )
        if publish:
            return self.publish_fact(
                fact_key, at=when, relation="RETRACTS", summary=summary
            )
        return {}

    def register_instance(
        self,
        instance_id: str,
        *,
        template_key: str = "world-war",
        occurred_fact_key: str | None = None,
        aftermath_fact_key: str | None = None,
        card_id: str = "",
        at: datetime | None = None,
    ) -> None:
        """Fixture: insert a real ``world_plot_instances`` row for a public fact."""
        when = at or self.now
        wpi_db.ensure_schema()
        conn = get_connection()
        seq = 1
        row = conn.execute(
            "SELECT MAX(sequence) AS m FROM world_plot_instances WHERE template_key = ?",
            (template_key,),
        ).fetchone()
        if row is not None and row["m"] is not None:
            seq = int(row["m"]) + 1
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO world_plot_instances("
                "instance_id, template_key, sequence, participants_json, "
                "aftermath_of_instance_id, occurred_fact_key, aftermath_fact_key, "
                "card_id, candidate_id, status, attributes_json, created_at, updated_at"
                ") VALUES (?, ?, ?, '[]', NULL, ?, ?, ?, NULL, 'OCCURRED', '{}', ?, ?)",
                (
                    instance_id,
                    template_key,
                    seq,
                    occurred_fact_key,
                    aftermath_fact_key,
                    card_id or "",
                    when.isoformat(),
                    when.isoformat(),
                ),
            )

    # -- contracts / trades --------------------------------------------------
    def create_contract(
        self,
        owner: str,
        title: str,
        terms: dict[str, Any],
        *,
        parties: Iterable[str] | None = None,
        sign: bool = False,
        activate: bool = False,
    ) -> str:
        self._sync_env()
        service = ContractService(self.event_store())
        service._refresh_settlement_for_accounts = lambda account_ids: None
        party_list = list(parties or [owner])
        contract_id = service.create_contract(
            kind="CUSTOM",
            title=title,
            terms=terms,
            parties=party_list,
            required_signers=[owner],
            actor_id=owner,
        )
        if sign or activate:
            service.sign_contract(contract_id=contract_id, signer=owner)
        if activate:
            service.activate_contract(contract_id=contract_id, actor_id=owner)
        return contract_id

    def set_position(self, account_id: str, symbol: str, quantity: float) -> None:
        conn = get_connection()
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?)",
                (account_id, symbol, float(quantity)),
            )

    def trade(
        self,
        symbol: str,
        buyer: str,
        seller: str,
        price: float,
        quantity: float,
        *,
        at: datetime | None = None,
    ) -> dict[str, Any]:
        """One real matched print (seller must already hold the position)."""
        self.set_now(at or self.now)
        if not hist_db.observer_positions(seller).get(symbol):
            self.set_position(seller, symbol, float(quantity))
        _, sell_matches = matching.submit_limit_order(
            account_id=seller, symbol=symbol, side="SELL", price=price, quantity=quantity
        )
        _, buy_matches = matching.submit_limit_order(
            account_id=buyer, symbol=symbol, side="BUY", price=price, quantity=quantity
        )
        return {"sell": sell_matches, "buy": buy_matches}


@contextmanager
def _isolated_history_world(tmp_path, monkeypatch):
    room = f"hist-{uuid.uuid4().hex[:10]}"
    monkeypatch.setattr(db_module, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(tmp_path / "global_studio.db"))
    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    secret = f"hist-secret-{uuid.uuid4().hex}"
    monkeypatch.setenv("IF_AUTH_SECRET", secret)
    monkeypatch.delenv("IF_ADMIN_TOKEN", raising=False)
    for key in _ENV_KEYS_CLEARED:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("IF_GAME_NOW_UTC", START.isoformat())

    token = room_id_var.set(room)
    world = HistoryWorld(room=room, tmp_path=tmp_path, monkeypatch=monkeypatch)
    world.auth_secret = secret
    try:
        schema.init_schema()
        nd_db.ensure_schema()
        for actor in ALL_USERS:
            create_account(actor, owner_type="user", initial_cash=100_000.0)
            news_db.create_user(actor)
        for symbol in ("AAA", "BBB"):
            securities_db.upsert_security(
                symbol=symbol, sector="TECH", status="TRADABLE", seed_price=10.0
            )
        world.client = TestClient(build_test_app())
        # Reserved bot identities cannot own a player token (authz refuses
        # them); robots consume history/context via service calls with their
        # account id, while HTTP routes are exercised with real player tokens.
        for actor in PLAYERS:
            world.tokens[actor] = _claim_token(world.client, room, actor)
        yield world
    finally:
        try:
            if world.client is not None:
                world.client.close()
        finally:
            close_connection(room)
            room_id_var.reset(token)


@pytest.fixture
def history_env(tmp_path, monkeypatch):
    """Isolated room + clock + real services + HTTP client with real tokens."""
    with _isolated_history_world(tmp_path, monkeypatch) as world:
        token = room_id_var.set(world.room)
        try:
            yield world
        finally:
            room_id_var.reset(token)


__all__ = [
    "START",
    "PLAYERS",
    "BOTS",
    "ALL_USERS",
    "HistoryWorld",
    "build_test_app",
    "history_env",
]
