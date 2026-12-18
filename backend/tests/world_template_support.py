"""Isolated test support for the P1.1 world-template tests.

Every path points at ``tmp_path``:

* ``IF_ROOM_DATA_ROOT`` / ``_get_db_path`` -> per-test room directory;
* ``IF_GLOBAL_STUDIO_DB`` -> per-test global studio database;
* ``room_meta`` helpers -> per-test meta paths;
* a fixed game clock (env + room anchors) so relative schedules are
  deterministic.

No default database, real ``backend/data`` or repository-level
``global_studio.db`` is touched.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]  # backend/
SRC = ROOT / "src"
TESTS = ROOT / "tests"
for _path in (str(SRC), str(TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

EPOCH = datetime(2026, 12, 17, 9, 0, 0, tzinfo=timezone.utc)
DAY2 = datetime(2026, 12, 19, 9, 0, 0, tzinfo=timezone.utc)
DAY = 86_400
_FAR_FUTURE = datetime(9999, 1, 1, tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def game_settings(*, epoch: datetime = EPOCH, scenario_id: Optional[str] = None, ai_mode: bool = False) -> Dict[str, Any]:
    anchor = iso(epoch)
    settings: Dict[str, Any] = {
        "game_time_enabled": True,
        "game_epoch_utc": anchor,
        "seconds_per_game_day": DAY,
        "time_speed_multiplier": 1.0,
        "holiday_every_days": 0,
        "holiday_length_days": 0,
        "game_time_paused": False,
        "game_clock_anchor_real_utc": anchor,
        "game_clock_anchor_logical_utc": anchor,
        "game_clock_anchor_speed_multiplier": 1.0,
        "ai_simulation_mode": bool(ai_mode),
    }
    if scenario_id:
        settings["scenario_id"] = scenario_id
    return settings


class WorldEnv:
    """Per-test isolated database/room environment."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from ifrontier.app import room_meta as room_meta_module
        from ifrontier.infra.sqlite import db as sqlite_db

        self.tmp_path = Path(tmp_path)
        self.monkeypatch = monkeypatch
        self.data_root = self.tmp_path / "roomdata"
        self.rooms_dir = self.data_root / "rooms"
        self.rooms_dir.mkdir(parents=True, exist_ok=True)
        self.global_db = self.tmp_path / "global_studio.db"
        self._rooms: List[str] = []
        self._started: List[str] = []

        monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(self.data_root))
        monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(self.global_db))
        monkeypatch.setenv("IF_GAME_NOW_UTC", iso(EPOCH))
        monkeypatch.setenv("IF_GAME_TIME_ENABLED", "true")
        monkeypatch.setenv("IF_GAME_EPOCH_UTC", iso(EPOCH))
        monkeypatch.setenv("IF_SECONDS_PER_GAME_DAY", str(DAY))
        monkeypatch.setenv("IF_GAME_TIME_SPEED_MULTIPLIER", "1")
        monkeypatch.setenv("IF_HOLIDAY_EVERY_DAYS", "0")
        monkeypatch.setenv("IF_HOLIDAY_LENGTH_DAYS", "0")
        monkeypatch.setenv("IF_AUTH_REQUIRED", "0")
        for key in (
            "IF_GAME_TIME_PAUSED",
            "IF_GAME_CLOCK_ANCHOR_REAL_UTC",
            "IF_GAME_CLOCK_ANCHOR_LOGICAL_UTC",
            "IF_GAME_CLOCK_ANCHOR_SPEED_MULTIPLIER",
        ):
            monkeypatch.delenv(key, raising=False)

        rooms_dir = self.rooms_dir
        data_root = self.data_root

        def _db_path(rid: str) -> Path:
            target = rooms_dir / str(rid)
            target.mkdir(parents=True, exist_ok=True)
            return target / "ledger.db"

        def _meta_path(rid: str) -> Path:
            return rooms_dir / str(rid) / "meta.json"

        monkeypatch.setattr(sqlite_db, "_get_db_path", _db_path)
        monkeypatch.setattr(room_meta_module, "get_room_meta_path", _meta_path)
        monkeypatch.setattr(room_meta_module, "get_rooms_dir", lambda: rooms_dir)
        monkeypatch.setattr(room_meta_module, "get_legacy_db_path", lambda: data_root / "ledger.db")
        if hasattr(room_meta_module, "get_data_root"):
            monkeypatch.setattr(room_meta_module, "get_data_root", lambda: data_root)

        # Keep the legacy API's global-db init flag per-test (it opens the env
        # path on every call, but only initializes it on the first call).
        from ifrontier.app import api as api_module

        monkeypatch.setattr(api_module, "_global_news_db_initialized", False, raising=False)
        monkeypatch.setattr(api_module, "_seed_default_scenario_if_empty", lambda conn: None, raising=False)

        # Offline model/network guards for deterministic ticks.
        from ifrontier.infra.llm.client import LlmClient

        monkeypatch.setattr(LlmClient, "for_task", staticmethod(lambda **kwargs: None))
        monkeypatch.setattr(LlmClient, "from_env", staticmethod(lambda: None))

    # -- room helpers --------------------------------------------------------

    @property
    def global_conn(self) -> sqlite3.Connection:
        from ifrontier.infra.sqlite.world_template import open_global_world_conn

        conn = open_global_world_conn(str(self.global_db))
        conn.row_factory = sqlite3.Row
        return conn

    def create_room(
        self,
        room_id: Optional[str] = None,
        *,
        scenario_id: Optional[str] = None,
        epoch: datetime = EPOCH,
        ai_mode: bool = False,
        extra_settings: Optional[Dict[str, Any]] = None,
    ) -> str:
        from ifrontier.app.room_meta import create_or_update_room_meta

        room = room_id or f"wt-room-{uuid4().hex[:10]}"
        settings = game_settings(epoch=epoch, scenario_id=scenario_id, ai_mode=ai_mode)
        if extra_settings:
            settings.update(extra_settings)
        create_or_update_room_meta(
            room,
            "user:host",
            name=room,
            game_settings=settings,
            ensure_game_started=True,
        )
        if room not in self._rooms:
            self._rooms.append(room)
        return room

    def initialize_room(self, room: str):
        """Run the real ``RoomEngine.initialize_db`` (no schedulers)."""

        from ifrontier.app.room_engine import RoomEngine

        engine = RoomEngine(room)
        engine.initialize_db()
        return engine

    def restart_room(self, room: str):
        """Simulate a room process restart: drop connections and boot again."""

        from ifrontier.infra.sqlite.db import close_connection

        close_connection(room)
        return self.initialize_room(room)

    async def start_room(self, room: str):
        from ifrontier.app.room_engine import room_manager

        await room_manager.start_room(room)
        if room not in self._started:
            self._started.append(room)
        return room_manager.get_room_engine(room)

    async def stop_room(self, room: str) -> None:
        from ifrontier.app.room_engine import room_manager

        await room_manager.stop_room(room)
        if room in self._started:
            self._started.remove(room)

    @staticmethod
    def silence_engine(engine: Any) -> None:
        """Pin random spawn timers and silence bot reaction adapters.

        Scenario cards, their runtime variants and the room clock remain fully
        production-driven; only unrelated random small-news/chain spawns and
        model reactions are held still so assertions are attributable.
        """

        tick_engine = getattr(engine, "news_tick_engine", None)
        if tick_engine is not None:
            tick_engine._small_news_interval_seconds = 10**12
            tick_engine._chain_interval_seconds = 10**12
            tick_engine._last_small_news_at = _FAR_FUTURE
            tick_engine._last_chain_at = _FAR_FUTURE
            runner = getattr(tick_engine, "_commonbot_emergency_runner", None)
            if runner is not None:
                runner.maybe_react = lambda **kwargs: []
                runner.maybe_react_on_market_open = lambda **kwargs: []
        runner = getattr(engine, "commonbot_emergency_runner", None)
        if runner is not None:
            runner.maybe_react = lambda **kwargs: []
            runner.maybe_react_on_market_open = lambda **kwargs: []

    def cleanup(self) -> None:
        from ifrontier.app.room_engine import room_manager
        from ifrontier.infra.sqlite.db import close_connection

        for room in list(self._started):
            try:
                asyncio.run(room_manager.stop_room(room))
            except Exception:
                pass
        for room in list(self._rooms):
            try:
                room_manager._rooms.pop(room, None)  # noqa: SLF001 - best-effort teardown
            except Exception:
                pass
            try:
                close_connection(room)
            except Exception:
                pass

    # -- ticking -------------------------------------------------------------

    def tick(self, room: str, at: datetime, *, limit: int = 50) -> Dict[str, Any]:
        """Run the production ``NewsTickEngine.tick`` once at an explicit instant."""

        from ifrontier.infra.sqlite.db import room_id_var
        from ifrontier.infra.sqlite.event_store import SqliteEventStore
        from ifrontier.services.news import NewsService
        from ifrontier.services.news_tick import NewsTickEngine

        token = room_id_var.set(room)
        try:
            store = SqliteEventStore()
            news = NewsService(store)
            engine = NewsTickEngine(
                store,
                news,
                small_news_interval_seconds=10**9,
                chain_interval_seconds=10**9,
            )
            engine._last_small_news_at = _FAR_FUTURE
            engine._last_chain_at = _FAR_FUTURE
            runner = engine._commonbot_emergency_runner
            runner.maybe_react = lambda **kwargs: []  # offline deterministic tick
            runner.maybe_react_on_market_open = lambda **kwargs: []
            return asyncio.run(engine.tick(now=at, limit=limit))
        finally:
            room_id_var.reset(token)

    async def tick_engine(self, room: str, engine: Any, at: datetime, *, limit: int = 50) -> Dict[str, Any]:
        """Run ``engine.news_tick_engine.tick`` under the room context.

        Production schedulers inherit ``room_id_var`` when their task is
        created; a test driving the same engine manually must bind it too,
        otherwise ``asyncio.to_thread`` workers resolve the default room.
        """

        from ifrontier.infra.sqlite.db import room_id_var

        token = room_id_var.set(room)
        try:
            return await engine.news_tick_engine.tick(now=at, limit=limit)
        finally:
            room_id_var.reset(token)

    def query(self, room: str, sql: str, params: Iterable[Any] = ()) -> List[Dict[str, Any]]:
        from ifrontier.infra.sqlite.db import get_connection, room_id_var

        token = room_id_var.set(room)
        try:
            conn = get_connection()
            return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
        finally:
            room_id_var.reset(token)

    def room_news(self, room: str, *, main_only: bool = False) -> List[Dict[str, Any]]:
        where = "WHERE variant_id IS NULL" if main_only else ""
        return self.query(room, f"SELECT * FROM news {where} ORDER BY rowid ASC")

    def room_main_by_text_prefix(self, room: str, prefix: str) -> Dict[str, Any]:
        for row in self.room_news(room, main_only=True):
            if str(row.get("text") or "").startswith(prefix):
                return row
        raise AssertionError(f"no main card with text prefix {prefix!r} in room {room}")

    def room_variants_for_text(self, room: str, marker: str) -> List[Dict[str, Any]]:
        return [
            row
            for row in self.room_news(room)
            if row.get("variant_id") is not None and marker in str(row.get("text") or "")
        ]


@pytest.fixture
def world_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = WorldEnv(tmp_path, monkeypatch)
    try:
        yield env
    finally:
        env.cleanup()


# ---------------------------------------------------------------------------
# Company helpers
# ---------------------------------------------------------------------------


def register_company(env: WorldEnv, room: str, symbol: str = "AAA") -> None:
    """Create a tradable security and its OPERATING company history."""

    from ifrontier.infra.sqlite.db import room_id_var
    from ifrontier.infra.sqlite.securities import upsert_security

    token = room_id_var.set(room)
    try:
        upsert_security(symbol=symbol, sector="TECH", status="TRADABLE", seed_price=10.0)
    finally:
        room_id_var.reset(token)


def exit_company(env: WorldEnv, room: str, *, symbol: str = "AAA", at: datetime) -> None:
    """Record a trusted world-event EXITED fact in this room."""

    from ifrontier.infra.sqlite.db import room_id_var
    from ifrontier.services.company_facts import (
        SOURCE_CONFIRMED_WORLD_EVENT,
        record_company_fact,
    )

    token = room_id_var.set(room)
    try:
        result = record_company_fact(
            event_id=f"world:test:{symbol}:exit:{uuid4().hex[:8]}",
            source_type=SOURCE_CONFIRMED_WORLD_EVENT,
            company_id=f"issuer:{symbol}",
            symbol=symbol,
            state="EXITED",
            occurred_at=at,
            reason="confirmed exit before the scheduled announcement",
            now=at,
        )
        assert result.applied is True
    finally:
        room_id_var.reset(token)


def scenario_cards(env: WorldEnv, scenario_id: str, *, main_only: bool = True) -> List[Dict[str, Any]]:
    from ifrontier.services import world_template as store

    pkg = store.export_scenario_package(scenario_id)
    if main_only:
        return list(pkg.get("cards") or [])
    return list(pkg.get("cards") or [])


def sample_package() -> Dict[str, Any]:
    """Sample A template: relative harbor strike, prewritten variants, a
    company-state guarded good-news branch and an always-allowed old-news branch.
    """

    return {
        "format": "ifrontier.world_package",
        "format_version": 2,
        "background_story": "海港样局 A：罢工、断网与旧闻。",
        "worldview": {
            "featured_symbols": ["AAA"],
            "market_open_note": "开市",
            "market_close_note": "闭市",
            "holiday_note": "假日",
            "overview_note": "海港样局",
        },
        "metadata": {"name": "海港样局 A", "time_mode": "relative"},
        "news_store_items": [
            {
                "kind": "RUMOR",
                "price_cash": 500.0,
                "description": "海港传闻",
                "requires_symbols": False,
                "trigger_mode": "IMMEDIATE",
                "tags": ["harbor"],
                "rarity": "COMMON",
                "chain_kind": None,
                "chain_defaults": {},
                "chain_tree": [],
                "enabled": True,
            },
            {
                "kind": "MAJOR_EVENT",
                "price_cash": 5000.0,
                "description": "海港链式事件",
                "requires_symbols": True,
                "trigger_mode": "AUTO_CHAIN",
                "tags": ["harbor", "chain"],
                "rarity": "EPIC",
                "chain_kind": "MAJOR_EVENT",
                "chain_defaults": {"seed": 11, "grant_count": 2},
                "chain_tree": [
                    {
                        "node_id": "chain_first",
                        "kind": "RUMOR",
                        "text": "链节点：码头开始清场。",
                        "scheduled_delay_seconds": 10,
                        "activation_prob": 1.0,
                        "symbols": ["AAA"],
                        "tags": ["harbor"],
                        "truth_payload": {"impact": "down"},
                        "parent_node_id": None,
                    },
                    {
                        "node_id": "chain_second",
                        "kind": "MAJOR_EVENT",
                        "text": "链节点：港口正式停摆。",
                        "scheduled_delay_seconds": 20,
                        "activation_prob": 1.0,
                        "symbols": ["AAA"],
                        "tags": ["harbor"],
                        "truth_payload": {"impact": "down"},
                        "parent_node_id": "chain_first",
                    },
                ],
                "enabled": True,
            },
        ],
        "cards": [
            {
                "local_id": "harbor_root",
                "kind": "MAJOR_EVENT",
                "text": "ROOT: 港口罢工预告，码头工会威胁下周停工。",
                "symbols": ["AAA", "BBB"],
                "tags": ["harbor", "root"],
                "truth_payload": {"impact": "down"},
                "rarity": "EPIC",
                "faction": "LABOR",
                "parent_local_id": None,
                "activation_prob": 1.0,
                "schedule": {"mode": "relative", "offset_seconds": 30},
                "scheduled_at": "2026-01-01T00:00:30+00:00",
                "variants": [
                    {
                        "local_id": "root_variant_a",
                        "variant_id": "root_variant_a",
                        "parent_variant_local_id": None,
                        "parent_variant_id": None,
                        "text": "PREWRITTEN: 罢工投票仍在进行。",
                        "author_id": "author",
                    },
                    {
                        "local_id": "root_variant_b",
                        "variant_id": "root_variant_b",
                        "parent_variant_local_id": "root_variant_a",
                        "parent_variant_id": "root_variant_a",
                        "text": "PREWRITTEN: 工会已通过罢工投票。",
                        "author_id": "author",
                    },
                ],
            },
            {
                "local_id": "harbor_good",
                "kind": "RUMOR",
                "text": "GOOD: 港口运营方与工会达成临时协议，罢工取消。",
                "symbols": ["AAA"],
                "tags": ["harbor", "good"],
                "truth_payload": {"impact": "up"},
                "rarity": "RARE",
                "faction": "LABOR",
                "parent_local_id": "harbor_root",
                "activation_prob": 1.0,
                "schedule": {"mode": "relative", "offset_seconds": 60},
                "scheduled_at": "2026-01-01T00:01:00+00:00",
                "success_criteria": {
                    "world_v1": {"company_state": {"symbol": "AAA", "state": "OPERATING"}},
                    "report_semantics": "operating",
                },
                "failure_outcome": {
                    "text": "ALT: 该企业已退出经营，原定利好报道不再发出。",
                    "reason": "COMPANY_STATE_MISMATCH",
                },
                "variants": [
                    {
                        "local_id": "good_variant_a",
                        "variant_id": "good_variant_a",
                        "parent_variant_local_id": None,
                        "parent_variant_id": None,
                        "text": "PREWRITTEN: 临时协议仍待会员批准。",
                        "author_id": "author",
                    }
                ],
            },
            {
                "local_id": "harbor_old",
                "kind": "REPORT",
                "text": "OLD: 旧闻回顾：五年前的同一次港口谈判。",
                "symbols": ["AAA"],
                "tags": ["harbor", "archive"],
                "truth_payload": {"impact": "neutral"},
                "rarity": "UNCOMMON",
                "faction": "PRESS",
                "parent_local_id": "harbor_root",
                "activation_prob": 1.0,
                "schedule": {"mode": "relative", "offset_seconds": 90},
                "scheduled_at": "2026-01-01T00:01:30+00:00",
                "success_criteria": {"report_semantics": "old_news"},
                "variants": [
                    {
                        "local_id": "old_variant_a",
                        "variant_id": "old_variant_a",
                        "parent_variant_local_id": None,
                        "parent_variant_id": None,
                        "text": "PREWRITTEN: 旧闻附注：当年的协议并未生效。",
                        "author_id": "author",
                    }
                ],
            },
        ],
    }


def pending_ids(env: WorldEnv, room: str) -> List[str]:
    from ifrontier.infra.sqlite import news as news_db
    from ifrontier.infra.sqlite.db import room_id_var

    token = room_id_var.set(room)
    try:
        return [c.card_id for c in news_db.list_pending_scenario_cards(limit=200)]
    finally:
        room_id_var.reset(token)


__all__ = [
    "DAY",
    "DAY2",
    "EPOCH",
    "WorldEnv",
    "exit_company",
    "game_settings",
    "iso",
    "pending_ids",
    "register_company",
    "sample_package",
    "scenario_cards",
    "world_env",
]
