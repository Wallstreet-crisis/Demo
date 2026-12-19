"""Real isolated-room fixture for M1 news-time queue acceptance.

Built on ``room_scenario_support.RoomTestEnv`` (real FastAPI app, real auth,
real RoomManager/schedulers, real SQLite ledger/event store, real matching)
with two deliberate differences:

* timing mode is pinned to ``timed`` (never the legacy default) and asserted
  through ``news_time.timing_mode()``;
* the bot runner is **not** silenced: ``maybe_react`` / ``react_to_delivery``
  remain production-real, but the timed path must route through the durable
  queue and ``process_scheduled_reaction`` (tests assert the fallback was not
  used).  Only random system-news/chain spawns are held still so assertions are
  attributable to the test's material.

All state lives under ``tmp_path``; the real default save is only read by the
environment's snapshot guard.  Zero LLM/network calls (offline adapters).
"""
from __future__ import annotations

import asyncio
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional
from uuid import UUID, uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]  # backend/
SRC = ROOT / "src"
TESTS = Path(__file__).resolve().parent
for _path in (str(SRC), str(TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from news_time_legacy import assert_timing_mode, pin_timed  # noqa: E402
from room_scenario_support import (  # noqa: E402
    EPOCH,
    _FAR_FUTURE,
    RoomTestEnv,
)

#: Deterministic 1x delays used by the M1 fixture.  All are 1x in-game seconds
#: and mirror the 设计/25 defaults (ordinary 12-24, slow 28-55, MM 8-15, etc.).
DEFAULT_TIMING_ENV = {
    "IF_NEWS_BOT_REACTION_DELAY_MIN": "12",
    "IF_NEWS_BOT_REACTION_DELAY_MAX": "12",
    "IF_NEWS_BOT_SLOW_REACTION_DELAY_MIN": "12",
    "IF_NEWS_BOT_SLOW_REACTION_DELAY_MAX": "12",
    "IF_NEWS_MM_GUIDANCE_DELAY_MIN": "10",
    "IF_NEWS_MM_GUIDANCE_DELAY_MAX": "10",
    "IF_NEWS_TRANSFER_DELAY_MIN": "3",
    "IF_NEWS_TRANSFER_DELAY_MAX": "3",
    "IF_NEWS_NATURAL_FORWARD_DELAY_MIN": "20",
    "IF_NEWS_NATURAL_FORWARD_DELAY_MAX": "20",
    "IF_NEWS_REACTION_EXPIRY_SECONDS": "0",
}


class TimedRoomEnv(RoomTestEnv):
    """``RoomTestEnv`` in timed mode with the real bot runner left enabled."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        pin_timed(monkeypatch)
        super().__init__(tmp_path, monkeypatch, timing_mode="timed")

    def _install_offline_guards(self) -> None:
        # Same offline model/cache guards as RoomTestEnv, but intentionally do
        # NOT silence CommonBotEmergencyRunner: the delayed judgment is the
        # behaviour under acceptance.
        from ifrontier.app import api as api_module
        from ifrontier.infra.llm.client import LlmClient

        mp = self.monkeypatch
        mp.setattr(LlmClient, "for_task", staticmethod(lambda **kwargs: None))
        mp.setattr(LlmClient, "from_env", staticmethod(lambda: None))

        async def _no_warmup(*args: Any, **kwargs: Any):
            return None

        mp.setattr(api_module, "_warm_player_bootstrap_data", _no_warmup)

    def _apply_pressure_control(self, room: str) -> None:
        # Silence only random system-news / chain spawns; keep bot runner and
        # quote/session schedulers production-real.
        from ifrontier.app import room_engine

        engine = room_engine.room_manager.get_room_engine(room)
        news_engine = getattr(engine, "news_tick_engine", None)
        if news_engine is not None:
            news_engine._small_news_interval_seconds = 10**12
            news_engine._chain_interval_seconds = 10**12
            news_engine._last_small_news_at = _FAR_FUTURE
            news_engine._last_chain_at = _FAR_FUTURE


def t(seconds: int | float) -> datetime:
    return EPOCH + timedelta(seconds=float(seconds))


def iso(dt: datetime | str) -> str:
    return (dt if isinstance(dt, str) else dt.isoformat())


class NewsTimeHarness:
    """Drive one real timed room through its production entries.

    ``env`` remains available for assertions (``env.query``, ``env.request``,
    ``env.wait_until``, ``env.restart_server`` ...).  Room-context helpers set
    ``room_id_var`` so direct engine calls and ``asyncio.to_thread`` workers
    resolve the same room database as HTTP requests.
    """

    def __init__(self, env: TimedRoomEnv, room: str) -> None:
        self.env = env
        self.room = room

    # -- room / clock -------------------------------------------------------

    @property
    def engine(self) -> Any:
        return self.env.engine(self.room)

    def now(self) -> datetime:
        state = self.env.clock_state(self.room)
        return datetime.fromisoformat(str(state["logical_now_utc"]))

    def set_clock(self, when: datetime | str) -> datetime:
        target = datetime.fromisoformat(iso(when))
        self.env.set_clock(self.room, target)
        return target

    def advance(self, seconds: float | timedelta) -> datetime:
        delta = seconds.total_seconds() if isinstance(seconds, timedelta) else float(seconds)
        self.env.advance_clock(self.room, delta)
        return self.now()

    def pause(self) -> dict[str, Any]:
        return self.env.pause_clock(self.room)

    def resume(self) -> dict[str, Any]:
        return self.env.resume_clock(self.room)

    def restart(self) -> list[str]:
        return self.env.restart_server(rooms=[self.room])

    # -- DB read helpers ----------------------------------------------------

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        return self.env.query(self.room, sql, params)

    def count(self, sql: str, params: Iterable[Any] = ()) -> int:
        rows = self.query(sql, params)
        return int(next(iter(rows[0].values()))) if rows else 0

    def wait_until(
        self, predicate: Callable[[], Any], *, timeout: float = 20.0, description: str = "condition"
    ) -> Any:
        return self.env.wait_until(predicate, timeout=timeout, description=description)

    # -- production entries -------------------------------------------------

    def create_material(
        self,
        *,
        actor: str = "host",
        at: datetime | str | None = None,
        kind: str = "MAJOR_EVENT",
        symbol: str = "BLUEGOLD",
        text: str = "BREAKING: BLUEGOLD 主干线路恢复，市场预期改善。",
        direction: str = "UP",
        impact_map: Mapping[str, str] | None = None,
        visible_claim: Mapping[str, Any] | None = None,
        truth_payload: Mapping[str, Any] | None = None,
        tags: Iterable[str] = (),
    ) -> tuple[str, str]:
        """Create one card + root version at ``at`` through the real service."""
        from ifrontier.services.news import NewsService
        from ifrontier.infra.sqlite.event_store import SqliteEventStore

        when = datetime.fromisoformat(iso(at)) if at is not None else self.now()
        impact = dict(impact_map) if impact_map is not None else {symbol: direction}
        truth = dict(truth_payload) if truth_payload is not None else {
            "direction": direction,
            "impact_map": impact,
        }
        claim = dict(visible_claim) if visible_claim is not None else {"impact_map": impact}
        with self.env.room_scope(self.room):
            news = NewsService(SqliteEventStore())
            card_id, _card_event = news.create_card(
                kind=kind,
                image_anchor_id=None,
                image_uri=None,
                truth_payload=truth,
                symbols=[symbol],
                tags=list(tags),
                actor_id=str(actor),
                now=when,
            )
            variant_id, _variant_event = news.emit_variant(
                card_id=card_id,
                author_id=str(actor),
                text=str(text),
                visible_claim=claim,
                now=when,
            )
        return card_id, variant_id

    def create_variant(
        self,
        card_id: str,
        *,
        actor: str = "host",
        at: datetime | str | None = None,
        text: str = "BREAKING: BLUEGOLD 主干线路未断，兑付正常。",
        symbol: str = "BLUEGOLD",
        direction: str = "UP",
        impact_map: Mapping[str, str] | None = None,
        visible_claim: Mapping[str, Any] | None = None,
        parent_variant_id: str | None = None,
    ) -> str:
        """Emit another version on an existing card (same source group)."""
        from ifrontier.services.news import NewsService
        from ifrontier.infra.sqlite.event_store import SqliteEventStore

        when = datetime.fromisoformat(iso(at)) if at is not None else self.now()
        impact = dict(impact_map) if impact_map is not None else {symbol: direction}
        claim = dict(visible_claim) if visible_claim is not None else {"impact_map": impact}
        with self.env.room_scope(self.room):
            news = NewsService(SqliteEventStore())
            variant_id, _variant_event = news.emit_variant(
                card_id=str(card_id),
                author_id=str(actor),
                text=str(text),
                parent_variant_id=parent_variant_id,
                visible_claim=claim,
                now=when,
            )
        return variant_id

    def promote(
        self,
        variant_id: str,
        *,
        actor: str = "user:host",
        spend_cash: float | None = None,
        limit: int = 1,
        idempotency_key: str | None = None,
        expect: int | tuple[int, ...] = 200,
    ) -> Any:
        """Call the legacy paid-promotion route ``POST /news/propagate``."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        body: dict[str, Any] = {
            "variant_id": str(variant_id),
            "from_actor_id": str(actor).removeprefix("user:"),
            "limit": int(limit),
        }
        if spend_cash is not None:
            body["spend_cash"] = float(spend_cash)
        resp = self.env.request(
            "POST",
            "/news/propagate",
            room=self.room,
            actor=actor,
            headers=headers,
            json=body,
            expect=expect,
        )
        return resp.json() if resp.status_code == 200 else {"status_code": resp.status_code, "text": resp.text}

    def portal_call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run a callable on the app portal event loop with room context set."""
        from ifrontier.infra.sqlite.db import room_id_var

        def _with_room() -> Any:
            token = room_id_var.set(self.room)
            try:
                return fn(*args, **kwargs)
            finally:
                room_id_var.reset(token)

        return self.env._portal_call(_with_room)

    def _start_chain_in_portal(self, **kwargs: Any) -> dict[str, Any]:
        from ifrontier.infra.sqlite.db import room_id_var

        token = room_id_var.set(self.room)
        try:
            return self.engine.news_tick_engine.start_chain(**kwargs)
        finally:
            room_id_var.reset(token)

    def start_chain(self, **kwargs: Any) -> dict[str, Any]:
        """Start a real news chain through the engine entry."""
        from functools import partial

        return self.env._portal_call(partial(self._start_chain_in_portal, **kwargs))

    def http_broadcast(
        self,
        variant_id: str,
        *,
        actor: str = "user:host",
        channel: str = "GLOBAL_MANDATORY",
        visibility_level: str = "NORMAL",
        idempotency_key: str | None = None,
        correlation_id: UUID | None = None,
        expect: int | tuple[int, ...] = 200,
    ) -> dict[str, Any]:
        """Publish through the real ``POST /news/broadcast`` route."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        body: dict[str, Any] = {
            "variant_id": str(variant_id),
            "actor_id": str(actor).removeprefix("user:"),
            "channel": channel,
            "visibility_level": visibility_level,
            "limit_users": 5000,
        }
        if correlation_id is not None:
            body["correlation_id"] = str(correlation_id)
        resp = self.env.request(
            "POST", "/news/broadcast", room=self.room, actor=actor, admin=True, headers=headers, json=body, expect=expect
        )
        return resp.json() if expect == 200 or isinstance(expect, tuple) else {}

    def inject_broadcast(
        self,
        variant_id: str,
        *,
        at: datetime | str,
        actor: str = "host",
        channel: str = "GLOBAL_MANDATORY",
        visibility_level: str = "NORMAL",
        force: bool | None = None,
        schedule: bool = True,
        correlation_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Stage a real broadcast at an exact room instant (material injection).

        Delivery rows and the ``news.broadcasted`` event are written by the
        real ``NewsService.broadcast_variant`` with ``now=at``; when
        ``schedule`` is true the production scheduling helper is invoked for
        the same event at ``at`` (the same call the HTTP/production call sites
        make) so delayed judgment tasks exist for this exposure.  This is how
        exact same-instant/after-decision counter-evidence is staged without
        racing the 1s scheduler loop.
        """
        from ifrontier.services.news import NewsService
        from ifrontier.infra.sqlite.event_store import SqliteEventStore
        from ifrontier.services import news_time

        when = datetime.fromisoformat(iso(at))
        with self.env.room_scope(self.room):
            news = NewsService(SqliteEventStore())
            delivered, event = news.broadcast_variant(
                variant_id=str(variant_id),
                channel=str(channel),
                visibility_level=str(visibility_level),
                actor_id=str(actor).removeprefix("user:"),
                limit_users=5000,
                correlation_id=correlation_id or uuid4(),
                now=when,
            )
            if schedule:
                news_time.schedule_broadcast_reactions(
                    self.engine.news_tick_engine._commonbot_emergency_runner,
                    broadcast_event=event,
                    now=when,
                    force=force,
                )
        return {"delivered": int(delivered), "event": event}

    def deliver(
        self,
        variant_id: str,
        to_player_id: str,
        *,
        at: datetime | str,
        from_actor: str = "host",
        reason: str = "PRIVATE_SHARE",
        visibility_level: str = "NORMAL",
        schedule: bool = True,
    ) -> dict[str, Any]:
        """Stage a real targeted delivery at an exact room instant."""
        from ifrontier.services.news import NewsService
        from ifrontier.infra.sqlite.event_store import SqliteEventStore
        from ifrontier.services import news_time

        when = datetime.fromisoformat(iso(at))
        with self.env.room_scope(self.room):
            news = NewsService(SqliteEventStore())
            delivery_id, event = news.deliver_variant(
                variant_id=str(variant_id),
                to_player_id=str(to_player_id),
                from_actor_id=str(from_actor).removeprefix("user:"),
                visibility_level=str(visibility_level),
                delivery_reason=str(reason),
                now=when,
            )
            scheduled = None
            if schedule and event is not None:
                scheduled = news_time.schedule_delivery_reaction(
                    self.engine.news_tick_engine._commonbot_emergency_runner,
                    delivery_event=event,
                    now=when,
                )
        return {"delivery_id": delivery_id, "event": event, "task": scheduled}

    def place_limit_order(
        self,
        *,
        player: str = "alice",
        symbol: str = "BLUEGOLD",
        side: str = "BUY",
        price: float = 1.0,
        quantity: float = 1.0,
        expect: int | tuple[int, ...] = 200,
    ) -> dict[str, Any]:
        """Place a real player order through ``POST /orders/limit``."""
        resp = self.env.request(
            "POST",
            "/orders/limit",
            room=self.room,
            actor=f"user:{player}",
            json={
                "player_id": str(player),
                "symbol": str(symbol),
                "side": str(side),
                "price": float(price),
                "quantity": float(quantity),
            },
            expect=expect,
        )
        return resp.json() if resp.status_code == 200 else {"status_code": resp.status_code, "text": resp.text}

    async def _tick_in_portal(self, now: datetime | str, limit: int = 50) -> dict[str, Any]:
        from ifrontier.infra.sqlite.db import room_id_var

        token = room_id_var.set(self.room)
        try:
            return await self.engine.news_tick_engine.tick(now=now, limit=limit)
        finally:
            room_id_var.reset(token)

    def tick_at(self, now: datetime | str | None = None, *, limit: int = 50) -> dict[str, Any]:
        """Run one full production tick at an explicit room instant."""
        target = self.now() if now is None else now
        return self.env._portal_call(self._tick_in_portal, target, limit)

    async def _due_only_in_portal(self, now: datetime | str, limit: int | None = None) -> dict[str, Any]:
        from ifrontier.infra.sqlite.db import room_id_var

        token = room_id_var.set(self.room)
        try:
            return await self.engine.news_tick_engine.process_due_only(now=now, limit=limit)
        finally:
            room_id_var.reset(token)

    def process_due_only(self, now: datetime | str | None = None, *, limit: int | None = None) -> dict[str, Any]:
        """Process only due time work through the engine's empty-room hook."""
        target = self.now() if now is None else now
        return self.env._portal_call(self._due_only_in_portal, target, limit)

    # -- common assertions / queries ---------------------------------------

    def tasks(self, *, kind: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM news_time_tasks"
        params: tuple[Any, ...] = ()
        if kind is not None:
            sql += " WHERE kind = ?"
            params = (kind,)
        sql += " ORDER BY rowid ASC"
        rows = self.query(sql, params)
        for row in rows:
            import json

            for key in ("payload_json", "result_json"):
                try:
                    row[key.replace("_json", "")] = json.loads(row.get(key) or "{}")
                except Exception:
                    row[key.replace("_json", "")] = {}
        return rows

    def reaction_tasks(self, *, variant_id: str | None = None) -> list[dict[str, Any]]:
        """M1 bot/MM reaction tasks only (excludes M2 propagation tasks)."""
        rows = [
            row
            for row in self.tasks()
            if str(row.get("kind") or "").startswith("NEWS_REACTION_")
        ]
        if variant_id is not None:
            rows = [row for row in rows if str(row.get("variant_id")) == str(variant_id)]
        return rows

    def forward_tasks(self) -> list[dict[str, Any]]:
        """Viral-flow natural-forward tasks created for the same deliveries."""
        return [
            row
            for row in self.tasks()
            if str(row.get("kind") or "").startswith("NEWS_PROPAGATION_")
        ]

    def wait_reaction_tasks(
        self,
        *,
        count: int | None = None,
        variant_id: str | None = None,
        timeout: float = 15.0,
        description: str = "reaction tasks settled",
    ) -> list[dict[str, Any]]:
        """Wait until reaction tasks exist (optionally ``count``) and are terminal."""

        def _check() -> list[dict[str, Any]] | None:
            rows = self.reaction_tasks(variant_id=variant_id)
            if not rows:
                return None
            if count is not None and len(rows) != count:
                return None
            if all(
                str(x.get("status")) in {"DONE", "FAILED", "EXPIRED", "CANCELLED"}
                for x in rows
            ):
                return rows
            return None

        return self.wait_until(_check, timeout=timeout, description=description)

    def bot_orders(self) -> list[dict[str, Any]]:
        return self.query(
            "SELECT order_id, account_id, symbol, side, price, quantity_remaining, status, created_at "
            "FROM orders WHERE account_id LIKE 'bot:%' ORDER BY rowid ASC"
        )

    def bot_trades(self) -> list[dict[str, Any]]:
        return self.query(
            "SELECT trade_id, symbol, price, quantity, occurred_at, event_id FROM market_trades "
            "WHERE quantity > 0 ORDER BY rowid ASC"
        )

    def bot_decisions(self) -> list[dict[str, Any]]:
        rows = self.query(
            "SELECT event_id, event_type, occurred_at, payload_json FROM events "
            "WHERE event_type LIKE '%bot%decision%' OR event_type LIKE '%reaction%' "
            "OR event_type LIKE '%commonbot%' ORDER BY rowid ASC"
        )
        import json

        for row in rows:
            try:
                row["payload"] = json.loads(row.get("payload_json") or "{}")
            except Exception:
                row["payload"] = {}
        return rows

    def reaction_state_events(self) -> list[dict[str, Any]]:
        rows = self.query(
            "SELECT event_id, event_type, occurred_at, payload_json FROM events "
            "WHERE event_id LIKE 'bot-reaction-state:%' ORDER BY rowid ASC"
        )
        import json

        for row in rows:
            try:
                row["payload"] = json.loads(row.get("payload_json") or "{}")
            except Exception:
                row["payload"] = {}
        return rows

    def cash(self, account_id: str) -> float:
        from ifrontier.infra.sqlite.ledger import get_snapshot

        with self.env.room_scope(self.room):
            return float(get_snapshot(str(account_id)).cash)


@pytest.fixture
def timed_news_room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Yield a factory creating a fresh real timed room per call.

    ``timing_env`` lets a test override delay windows before room creation
    (e.g. slow institutions 28-55s for open-backlog/multi-cohort assertions).
    The room defaults to no presence, so only explicit ticks / the empty-room
    due-only hook process time tasks unless ``presence=True`` is requested.
    """

    for key, value in DEFAULT_TIMING_ENV.items():
        monkeypatch.setenv(key, value)
    env = TimedRoomEnv(tmp_path, monkeypatch)
    harnesses: list[NewsTimeHarness] = []
    try:
        assert_timing_mode("timed")

        def _make(
            tag: str = "m1",
            *,
            presence: bool = False,
            settings: Mapping[str, Any] | None = None,
            players: Mapping[str, float] | None = None,
            clock: datetime | str | None = None,
        ) -> NewsTimeHarness:
            room = env.create_room(
                tag=tag,
                settings=dict(settings) if settings else None,
                presence=presence,
            )
            env.setup_players(room, dict(players or {"host": 100_000.0, "alice": 200_000.0}))
            harness = NewsTimeHarness(env, room)
            if clock is not None:
                harness.set_clock(clock)
            harnesses.append(harness)
            return harness

        yield _make
    finally:
        env.teardown()


__all__ = [
    "DEFAULT_TIMING_ENV",
    "EPOCH",
    "NewsTimeHarness",
    "TimedRoomEnv",
    "iso",
    "t",
    "timed_news_room",
]
