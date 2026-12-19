"""Isolated harness for M2-A viral propagation tests (设计 25/27).

Every test gets a throw-away SQLite room under ``tmp_path``, real ledger/event
store/news/rights tables, real ``NewsService``/time-core queue + our flow
tables, and a minimal FastAPI app carrying the real ``AuthzMiddleware`` +
``/auth/claim`` + ``news_flow_api`` router.  The room clock is the controllable
``IF_GAME_NOW_UTC`` override; no wall-clock sleep, online model, browser or
default save is used.

Typical usage::

    env = propagation_env
    env.add_bot("bot:a")
    env.add_player("user:carol")
    card_id, root = env.seed_variant(publisher="user:alice", text="root")
    env.deliver(root, "bot:a", reason="PAID_PROMOTION")   # seed receipt
    env.run_until(120)                                    # advance due tasks
    env.edges(); env.opportunities(); env.receipts()

Deliveries seeded via :meth:`deliver` use the production ``NewsService`` (room
clock persisted to ``news_deliveries.delivered_at``); manual forwards go through
the real HTTP route with real session tokens.
"""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = Path(__file__).resolve().parent
for _path in (str(SRC), str(TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from ifrontier.app import room_engine  # noqa: E402
from ifrontier.app.authz import AuthzMiddleware, router as authz_router  # noqa: E402
from ifrontier.app.news_flow_api import router as news_flow_router  # noqa: E402
from ifrontier.infra.sqlite import db, news as news_db, schema  # noqa: E402
from ifrontier.infra.sqlite import news_flow as flow_db  # noqa: E402
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot  # noqa: E402
from ifrontier.services import news_propagation, news_time  # noqa: E402
from ifrontier.services import rights as rights_service  # noqa: E402
from ifrontier.services.news import NewsService  # noqa: E402

BASE_NOW = datetime(2026, 12, 18, 0, 0, 0, tzinfo=timezone.utc)
DEFAULT_SEED = "propagation-test-seed"


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _parse(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


@dataclass
class RecordingReactionRunner:
    """Stub bot runner recording time-core reaction scheduling calls."""

    delivery_calls: List[Dict[str, Any]] = field(default_factory=list)
    broadcast_calls: List[Dict[str, Any]] = field(default_factory=list)

    def schedule_delivery_reaction(self, *, delivery_event: Any = None, now: Any = None) -> None:
        payload = getattr(delivery_event, "payload", {}) or {}
        self.delivery_calls.append(
            {
                "event_id": getattr(delivery_event, "event_id", None),
                "payload": dict(payload),
                "now": _iso(now) if isinstance(now, datetime) else now,
            }
        )
        return None

    def schedule_broadcast_reactions(self, *, broadcast_event: Any = None, now: Any = None, force: bool = False) -> None:
        payload = getattr(broadcast_event, "payload", {}) or {}
        self.broadcast_calls.append(
            {"event_id": getattr(broadcast_event, "event_id", None), "payload": dict(payload)}
        )
        return None


@dataclass
class PropagationEnv:
    tmp_path: Path
    monkeypatch: pytest.MonkeyPatch
    room: str
    client: TestClient
    base_headers: Dict[str, str]
    tokens: Dict[str, str] = field(default_factory=dict)
    last_process: Dict[str, Any] = field(default_factory=dict)

    # -- clock ------------------------------------------------------------
    def t(self, seconds: float) -> datetime:
        return BASE_NOW + timedelta(seconds=float(seconds))

    def set_now(self, seconds: float | datetime) -> datetime:
        when = self.t(seconds) if not isinstance(seconds, datetime) else seconds
        self.monkeypatch.setenv("IF_GAME_NOW_UTC", _iso(when))
        return when

    def current_dt(self) -> datetime:
        from ifrontier.services.game_time import economic_now

        return economic_now()

    # -- auth / HTTP ------------------------------------------------------
    def auth(self, actor: str, *, key: Optional[str] = None) -> Dict[str, str]:
        if actor not in self.tokens:
            resp = self.client.post(
                "/auth/claim", json={"actor_id": actor}, headers=self.base_headers
            )
            assert resp.status_code == 200, resp.text
            self.tokens[actor] = resp.json()["token"]
        headers = {**self.base_headers, "X-Player-Token": self.tokens[actor]}
        if key is not None:
            headers["Idempotency-Key"] = key
        return headers

    def post(
        self,
        path: str,
        *,
        actor: str,
        body: Mapping[str, Any] | None = None,
        key: Optional[str] = None,
        headers: Optional[Mapping[str, str]] = None,
    ):
        hdrs = self.auth(actor, key=key)
        if headers:
            hdrs.update(dict(headers))
        return self.client.post(path, headers=hdrs, json=dict(body or {}))

    def get(
        self,
        path: str,
        *,
        actor: str,
        params: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
    ):
        hdrs = self.auth(actor)
        if headers:
            hdrs.update(dict(headers))
        return self.client.get(path, headers=hdrs, params=dict(params or {}))

    # -- accounts / relationships ----------------------------------------
    def add_account(
        self,
        account_id: str,
        *,
        cash: float = 100_000.0,
        owner_type: str = "user",
        news_user: bool = True,
    ) -> str:
        actor = str(account_id).strip().lower()
        create_account(actor, owner_type=owner_type, initial_cash=float(cash))
        if news_user:
            news_db.create_user(actor)
        return actor

    def add_bot(self, name: str, *, cash: float = 100_000.0) -> str:
        account = name if name.startswith(("bot:", "commonbot:", "mm:")) else f"bot:{name}"
        self.add_account(account, cash=cash, owner_type="bot", news_user=True)
        return account

    def add_player(self, name: str, *, cash: float = 100_000.0) -> str:
        account = name if name.startswith("user:") else f"user:{name}"
        self.add_account(account, cash=cash, owner_type="user", news_user=True)
        return account

    def follow(self, follower: str, followee: str) -> None:
        news_db.follow(str(follower).strip().lower(), str(followee).strip().lower())

    def create_contract(self, *, parties: Sequence[str], creator: str) -> str:
        """Real CUSTOM contract row (used for trade/contract contact selection)."""
        from ifrontier.services.contracts import ContractService

        service = ContractService(SqliteEventStore())
        contract_id = service.create_contract(
            kind="CUSTOM",
            title=f"propagation contact {uuid4().hex[:6]}",
            terms={"note": "contact fixture", "clauses": ["contact"]},
            parties=[str(p).strip().lower() for p in parties],
            required_signers=[str(p).strip().lower() for p in parties],
            actor_id=str(creator).strip().lower(),
        )
        return str(contract_id)

    def issue_unique_credential(self, holder: str, *, kind: str = "TEST_UNIQUE", subject: str = "unique-asset") -> str:
        """Issue a one-off credential so copy tests can assert it is untouched."""
        credential_id = f"cred:{uuid4()}"
        rights_service.issue_credential(
            credential_id=credential_id,
            kind=kind,
            issuer_id="system",
            holder_id=str(holder).strip().lower(),
            subject_id=str(subject).strip().lower(),
            event_id=f"evt:{uuid4()}",
            actor_id="system",
            now=self.current_dt(),
        )
        return credential_id

    # -- news seeding (real services / room clock) ------------------------
    def news_service(self) -> NewsService:
        return NewsService(SqliteEventStore())

    def seed_root(
        self,
        *,
        publisher: str = "user:alice",
        text: str = "root text",
        kind: str = "RUMOR",
        tags: Sequence[str] = (),
        symbols: Sequence[str] = ("BLUEGOLD",),
        truth_payload: Optional[Mapping[str, Any]] = None,
        grant_owner: bool = True,
    ) -> Tuple[str, str]:
        publisher = str(publisher).strip().lower()
        service = self.news_service()
        card_id, _ = service.create_card(
            kind=kind,
            image_anchor_id=None,
            image_uri=None,
            truth_payload=dict(truth_payload or {"note": "propagation fixture"}),
            symbols=list(symbols),
            tags=list(tags),
            actor_id=publisher,
            now=self.current_dt(),
        )
        variant_id, _ = service.emit_variant(
            card_id=card_id,
            author_id=publisher,
            text=text,
            now=self.current_dt(),
        )
        if grant_owner:
            service.grant_ownership(
                card_id=card_id, to_user_id=publisher, granter_id="system", now=self.current_dt()
            )
        return str(card_id), str(variant_id)

    def seed_child(
        self,
        parent_variant_id: str,
        *,
        editor: str = "user:alice",
        new_text: str = "root text!",
    ) -> Tuple[str, str]:
        """Create a same-source child version through the real mutation service."""
        parent = news_db.get_variant(str(parent_variant_id))
        assert parent is not None, "parent variant missing"
        editor = str(editor).strip().lower()
        service = self.news_service()
        new_variant_id, _ = service.mutate_variant(
            parent_variant_id=str(parent_variant_id),
            editor_id=editor,
            new_text=str(new_text),
            now=self.current_dt(),
        )
        return str(parent.get("card_id") or ""), str(new_variant_id)

    def seed_variant(
        self,
        *,
        publisher: str = "user:alice",
        text: str = "root text",
        kind: str = "RUMOR",
        tags: Sequence[str] = (),
        truth_payload: Optional[Mapping[str, Any]] = None,
        parent_variant_id: Optional[str] = None,
        editor: Optional[str] = None,
    ) -> Tuple[str, str]:
        if parent_variant_id:
            return self.seed_child(parent_variant_id, editor=editor or publisher, new_text=text)
        return self.seed_root(
            publisher=publisher, text=text, kind=kind, tags=tags, truth_payload=truth_payload
        )

    def deliver(
        self,
        variant_id: str,
        to_user: str,
        *,
        frm: str = "system",
        reason: str = "PAID_PROMOTION",
        visibility: str = "NORMAL",
        correlation_id: Any = None,
    ) -> str:
        """Real targeted delivery at the current room clock."""
        service = self.news_service()
        delivery_id, _event = service.deliver_variant(
            variant_id=str(variant_id),
            to_player_id=str(to_user).strip().lower(),
            from_actor_id=str(frm).strip().lower(),
            visibility_level=str(visibility),
            delivery_reason=str(reason),
            correlation_id=correlation_id if correlation_id is None else correlation_id,
            now=self.current_dt(),
        )
        assert delivery_id, "delivery was not created"
        return str(delivery_id)

    def broadcast(self, variant_id: str, *, actor: str = "system", channel: str = "GLOBAL_MANDATORY") -> int:
        service = self.news_service()
        delivered, _event = service.broadcast_variant(
            variant_id=str(variant_id),
            channel=str(channel),
            visibility_level="NORMAL",
            actor_id=str(actor).strip().lower(),
            limit_users=5000,
            now=self.current_dt(),
        )
        return int(delivered)

    def seed_protected_market_instance(
        self,
        variant_id: str,
        *,
        owner: str = "user:bob",
        disclose: bool = False,
        rights: Optional[Mapping[str, Any]] = None,
    ) -> str:
        """Seed a real protected-market inventory instance for a variant.

        Uses the real ``news_inventory_instances`` table (holder-owned, ACTIVE,
        ``disclose=False`` by default) so material-restriction checks see the
        same rights shape as a purchased market original.  Tests assert this
        holding is unchanged after forwarding.
        """
        from ifrontier.infra.sqlite import news_market as market_db

        variant = news_db.get_variant(str(variant_id))
        assert variant is not None, "variant missing for protected market instance"
        instance_id = f"inst:{uuid4()}"
        payload = {"disclose": bool(disclose), "hold": True, "resale": True, "cite": True}
        payload.update(dict(rights or {}))
        market_db.insert_instance(
            {
                "instance_id": instance_id,
                "card_id": str(variant.get("card_id") or ""),
                "variant_id": str(variant_id),
                "kind": str(variant.get("kind") or "RUMOR"),
                "source": "test",
                "offer_id": f"offer:{uuid4()}",
                "owner_id": str(owner).strip().lower(),
                "status": "ACTIVE",
                "delivery_mode": "IMMEDIATE",
                "delivery_state": "DELIVERED",
                "permissions_json": {},
                "rights_json": payload,
                "origin": "test",
                "metadata_json": {},
                "acquired_at": _iso(self.current_dt()),
                "updated_at": _iso(self.current_dt()),
                "activated_at": _iso(self.current_dt()),
            }
        )
        return instance_id

    # -- reaction integration --------------------------------------------
    def install_reaction_runner(self) -> RecordingReactionRunner:
        runner = RecordingReactionRunner()
        news_propagation.register_reaction_runner(runner)
        return runner

    # -- forward helpers --------------------------------------------------
    def manual_forward(
        self,
        actor: str,
        variant_id: str,
        *,
        targets: Optional[Sequence[str]] = None,
        followers: bool = False,
        key: Optional[str] = None,
        body_extra: Optional[Mapping[str, Any]] = None,
    ):
        body: Dict[str, Any] = {"variant_id": str(variant_id)}
        if targets is not None:
            body["to_player_ids"] = [str(t).strip().lower() for t in targets]
        if followers:
            body["followers"] = True
        if body_extra:
            body.update(dict(body_extra))
        return self.post("/news/forward", actor=actor, body=body, key=key or f"fwd-{uuid4()}")

    # -- due processing / controlled clock --------------------------------
    def process(self, *, limit: int | None = None, runner: Any = None) -> Dict[str, Any]:
        self.last_process = news_propagation.process_due(
            now=self.current_dt(), limit=limit, runner=runner
        )
        return self.last_process

    def _next_due_dt(self) -> Optional[datetime]:
        candidates: List[datetime] = []
        try:
            for task in news_time.list_tasks(status="PENDING", limit=1000):
                due = _parse(task.get("due_at"))
                if due is not None:
                    candidates.append(due)
        except Exception:
            pass
        try:
            for opp in flow_db.list_opportunities(status="PENDING", limit=1000):
                due = _parse(opp.get("decision_due_at"))
                if due is not None:
                    candidates.append(due)
            for edge in flow_db.list_edges(status="PENDING", limit=1000):
                due = _parse(edge.get("planned_delivered_at"))
                if due is not None:
                    candidates.append(due)
        except Exception:
            pass
        return min(candidates) if candidates else None

    def run_until(
        self, target_seconds: float, *, max_steps: int = 200, runner: Any = None
    ) -> Dict[str, Any]:
        """Advance the room clock through due task times up to ``target_seconds``.

        Each due instant is visited in order (so natural decisions happen near
        their real due times instead of all being late-executed at the end),
        then due propagation tasks are processed.  Returns the last process
        outcome.  Pass ``runner=`` to let time-core run real bot reaction tasks.
        """
        target = self.t(target_seconds)
        now = self.current_dt()
        if now > target:
            target = now
        outcome = self.process(runner=runner)
        steps = 0
        while steps < max_steps:
            due = self._next_due_dt()
            now = self.current_dt()
            if due is None or due > target:
                if now < target:
                    self.set_now(target)
                outcome = self.process(runner=runner)
                break
            when = due if due > now else now
            if when > target:
                when = target
            self.set_now(when)
            outcome = self.process(runner=runner)
            steps += 1
            if when >= target:
                # Process anything else that became due exactly at target.
                while steps < max_steps:
                    nxt = self._next_due_dt()
                    if nxt is None or nxt > target:
                        break
                    self.set_now(max(nxt, target))
                    outcome = self.process(runner=runner)
                    steps += 1
                break
        return outcome

    # -- queries ----------------------------------------------------------
    def query(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        rows = get_connection().execute(sql, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def count(self, sql: str, params: Sequence[Any] = ()) -> int:
        row = get_connection().execute(sql, tuple(params)).fetchone()
        return int(row[0]) if row is not None else 0

    def edges(self, **filters: Any) -> List[Dict[str, Any]]:
        return flow_db.list_edges(**filters)

    def opportunities(self, **filters: Any) -> List[Dict[str, Any]]:
        return flow_db.list_opportunities(**filters)

    def receipts(self, **filters: Any) -> List[Dict[str, Any]]:
        return flow_db.list_receipts(**filters)

    def tasks(self, **filters: Any) -> List[Dict[str, Any]]:
        return news_time.list_tasks(**filters)

    def deliveries(self, **filters: Any) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        for key, value in filters.items():
            if value is not None:
                clauses.append(f"{key} = ?")
                params.append(value)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return self.query(
            f"SELECT rowid AS _rowid, * FROM news_deliveries{where} ORDER BY delivered_at ASC, rowid ASC",
            params,
        )

    def cash(self, actor: str) -> float:
        return float(get_snapshot(actor).cash)

    def close(self) -> None:
        try:
            self.client.close()
        finally:
            close_connection(self.room)


@pytest.fixture
def propagation_env(tmp_path, monkeypatch):
    base = tmp_path / "propagation-rooms"
    base.mkdir(parents=True, exist_ok=True)
    room = f"prop-{uuid4().hex[:10]}"
    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path / "room-data-root"))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(tmp_path / "global_studio.db"))
    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"propagation-secret-{uuid4().hex}")
    monkeypatch.setenv("IF_ADMIN_TOKEN", f"propagation-admin-{uuid4().hex}")
    monkeypatch.delenv("IF_AUTH_TTL_SECONDS", raising=False)
    monkeypatch.delenv("IF_PAYTEST_FAIL_INIT", raising=False)
    for key in (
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
    monkeypatch.setenv("IF_GAME_NOW_UTC", _iso(BASE_NOW))
    monkeypatch.setenv("IF_NEWS_TIMING_MODE", "timed")
    monkeypatch.setenv("IF_NEWS_FLOW_SEED", DEFAULT_SEED)
    # Per-test defaults; tests may override through monkeypatch/env helpers.
    monkeypatch.delenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", raising=False)
    monkeypatch.delenv("IF_NEWS_FLOW_SEED", raising=False)
    monkeypatch.delenv("IF_NEWS_NATURAL_ALLOW_PRIVATE", raising=False)
    monkeypatch.delenv("IF_NEWS_NATURAL_ALLOW_PROTECTED_MARKET", raising=False)
    monkeypatch.delenv("IF_NEWS_NATURAL_FORWARD_PLAYERS", raising=False)
    monkeypatch.delenv("IF_NEWS_NATURAL_FALLBACK_TO_REACHABLE", raising=False)
    monkeypatch.delenv("IF_NEWS_NATURAL_TARGETS_MIN", raising=False)
    monkeypatch.delenv("IF_NEWS_NATURAL_TARGETS_MAX", raising=False)
    monkeypatch.delenv("IF_NEWS_NATURAL_MAX_DEPTH", raising=False)
    monkeypatch.delenv("IF_NEWS_NATURAL_MAX_EDGES_PER_VARIANT", raising=False)
    monkeypatch.delenv("IF_NEWS_FORWARD_MAX_TARGETS", raising=False)
    for key in (
        "IF_NEWS_TRANSFER_DELAY_MIN",
        "IF_NEWS_TRANSFER_DELAY_MAX",
        "IF_NEWS_NATURAL_FORWARD_DELAY_MIN",
        "IF_NEWS_NATURAL_FORWARD_DELAY_MAX",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("IF_NEWS_FLOW_SEED", DEFAULT_SEED)
    news_propagation.register_reaction_runner(None)
    monkeypatch.setattr(db, "_get_db_path", lambda rid: base / f"{rid}.db")
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)

    token = room_id_var.set(room)
    env: Optional[PropagationEnv] = None
    try:
        schema.init_schema()
        flow_db.init_news_flow_schema()
        from ifrontier.infra.sqlite import news_time as time_db

        time_db.init_news_time_schema()
        app = FastAPI()
        app.include_router(authz_router)
        app.include_router(news_flow_router)
        app.add_middleware(AuthzMiddleware)
        client = TestClient(app)
        env = PropagationEnv(
            tmp_path=tmp_path,
            monkeypatch=monkeypatch,
            room=room,
            client=client,
            base_headers={"X-Room-Id": room},
        )
        # Standard fixture actors: one human author/reader, one recipient human,
        # and three bots (natural forwarding + reachable pool).
        env.add_player("alice")
        env.add_player("carol")
        env.add_bot("bot:a")
        env.add_bot("bot:b")
        env.add_bot("bot:c")
        yield env
    finally:
        try:
            if env is not None:
                env.close()
        finally:
            news_propagation.register_reaction_runner(None)
            room_id_var.reset(token)


__all__ = [
    "BASE_NOW",
    "DEFAULT_SEED",
    "PropagationEnv",
    "propagation_env",
    "news_db",
    "news_propagation",
    "news_time",
    "get_connection",
]
