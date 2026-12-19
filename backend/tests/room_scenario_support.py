"""正式房间验收共享夹具（设计/23 §2、§4）。

本模块为 ``test_room_information_lifecycle.py``、``test_room_late_report.py``
与 ``test_room_seventh_guarantee.py`` 提供一套**真实房间**夹具：

* 真实 ``RoomManager.start_room/stop_room``（经 HTTP ``/rooms`` 与
  ``/rooms/{id}/activate|close`` 进入），每个房间真实启动全部生产调度器；
* 真实 FastAPI 应用（``app.main.create_app``）、真实认证中间件
  （``IF_AUTH_REQUIRED=1`` + 每测试随机 ``IF_AUTH_SECRET``）、真实 SQLite
  账本/事件库/鉴权表；
* 真实 ``/auth/claim`` 领 token、真实 ``/players/bootstrap`` 入局、真实
  ``presence`` WebSocket 让调度器通过 human gate（不启用 ``ai_simulation_mode``）；
* 受控房间时钟：沿用房间 meta 的 ``game_time_enabled / game_epoch_utc /
  game_clock_anchor_*`` 与 ``IF_GAME_NOW_UTC``，支持设定逻辑时刻、推进逻辑
  时刻、暂停/恢复/调速（后三者走真实 ``/admin/clock/*`` 生产入口）；
* 条件等待 helper（``room_scenario_wait.py``）：轮询 DB/API 状态直到条件
  成立，超时给出最后状态与错误，不做固定 sleep 断言（负向“无回调”检查除外，
  见 ``observe_quiet``）；
* 只读观察与真实数据守卫（``room_scenario_observation.py``）：真实账本、
  事件、合约与表计数读数；teardown 比对真实 ``backend/data`` 快照；
* 可读记录（``room_scenario_utils.py``）：``record()`` 输出 Markdown+JSON，
  列出局内时刻、玩家动作、服务自动动作、声明版本、账本增减、可见对象与
  重复执行结果，并标注每个动作的正式入口。

边界与“绝不触碰真实数据”
------------------------
* 所有房间目录/元数据/连接都指向 ``tmp_path``：monkeypatch
  ``sqlite_db._get_db_path``、``room_meta.get_room_meta_path/get_rooms_dir/
  get_legacy_db_path``，并设置 ``IF_GLOBAL_STUDIO_DB`` 到临时目录；
* 使用独立 ``create_app()`` 并把 lifespan 换成空上下文，**不会**自动拉起
  ``default`` 房间；所有测试只使用带随机后缀的非 ``default`` 房间；
* fixture 结束时对比真实 ``backend/data``（及 ``global_studio.db`` 等）的
  文件快照，任何改动都会报错；
* LLM/在线模型被显式关闭（``LlmClient.for_task/from_env -> None``），
  机器人对广播的模型/启发式反应被静默（属于离线 adapter 边界），并关闭
  随机“系统小新闻/事件链”定时投放，避免它们污染验收断言；新闻 tick、
  合约规则与认证 tick 等生产调度本身仍真实运行。

什么没有被替换
--------------
认证/合约/证据/信用/经济解释等写入**不**在本模块直接调用：正式验收测试
必须经 HTTP 应用入口、真实房间初始化与生产调度完成经济动作。本模块只做
测试环境、时钟、读数和记录导出；不调用 ``AttestationService.tick`` 或任何
“替玩家执行”的服务方法。
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]  # backend/
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import room_engine, room_meta as room_meta_module  # noqa: E402
from ifrontier.app import main as main_module  # noqa: E402
from ifrontier.app.main import create_app  # noqa: E402
from ifrontier.app.ws import hub  # noqa: E402
from ifrontier.infra.llm.client import LlmClient  # noqa: E402
from ifrontier.infra.sqlite import db as sqlite_db  # noqa: E402
from ifrontier.services import auth as auth_service  # noqa: E402
from ifrontier.services.game_time import (  # noqa: E402
    _refresh_room_override_cache,
    room_clock_state,
)

from room_scenario_observation import RoomObservationMixin  # noqa: E402
from room_scenario_utils import (  # noqa: E402
    DAY,
    EPOCH,
    _FAR_FUTURE,
    ReadableRecord,
    RecordStep,
    _noop_lifespan,
    day,
    default_game_settings,
    diff_snapshots,
    event_key,
    event_member,
    iso,
    normalize_actor,
    parse_dt,
    snapshot_real_data,
)
from room_scenario_wait import RoomWaitMixin  # noqa: E402

_ROOM_ID_RE = re.compile(r"^[a-zA-Z0-9_\-]{1,64}$")

class RoomTestEnv(RoomObservationMixin, RoomWaitMixin):
    """One isolated test world with a real FastAPI app and real RoomManager."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        timing_mode: str = "legacy",
    ) -> None:
        # Old formal-room tests keep the pre-M1 immediate timing semantics.
        # New timed tests MUST pass timing_mode="timed" (and may assert
        # news_time.timing_mode() == "timed"); never rely on the default for
        # new acceptance coverage.
        normalized_mode = str(timing_mode or "legacy").strip().lower()
        if normalized_mode in {"immediate", "legacy", "immediate_legacy"}:
            normalized_mode = "legacy"
        elif normalized_mode in {"timed", "time", "delayed"}:
            normalized_mode = "timed"
        else:
            raise ValueError(
                f"timing_mode must be 'legacy' or 'timed', got {timing_mode!r}"
            )
        self.timing_mode = normalized_mode
        self.monkeypatch = monkeypatch
        self.tmp_path = Path(tmp_path)
        self.base = self.tmp_path / "formal-rooms"
        self.rooms_dir = self.base / "rooms"
        self.default_dir = self.base / "default-room"
        self.rooms_dir.mkdir(parents=True, exist_ok=True)
        self.default_dir.mkdir(parents=True, exist_ok=True)
        self.records_dir = self.tmp_path / "records"

        self.auth_secret = f"formal-room-secret-{uuid4().hex}"
        self.admin_token = f"formal-room-admin-{uuid4().hex}"
        self._app = create_app()
        # Never auto-start the real "default" room on lifespan enter/exit.
        self._app.router.lifespan_context = _noop_lifespan
        self._client_cm: TestClient | None = None
        self.client: TestClient | None = None
        self._tokens: dict[tuple[str, str], str] = {}
        self._presence: dict[str, Any] = {}
        self._known_rooms: list[str] = []
        self._start_steps: dict[str, list[str]] = {}
        self._records: dict[str, ReadableRecord] = {}
        self.write_retries: list[dict[str, Any]] = []
        self._real_before = snapshot_real_data()
        self._other_active_before = {
            rid for rid in room_engine.room_manager.get_active_rooms() if rid != "default"
        }

        self._install_isolation()
        self._install_offline_guards()
        self._open_client()

    # -- isolation / guards --------------------------------------------------

    def _install_isolation(self) -> None:
        mp = self.monkeypatch
        base = self.base
        rooms_dir = self.rooms_dir
        default_dir = self.default_dir

        def _db_path(rid: str) -> Path:
            if rid == "default":
                target = default_dir
            else:
                if not _ROOM_ID_RE.match(str(rid)):
                    raise ValueError(f"unsafe room id for test harness: {rid!r}")
                target = rooms_dir / str(rid)
            target.mkdir(parents=True, exist_ok=True)
            return target / "ledger.db"

        def _meta_path(rid: str) -> Path:
            if rid == "default":
                return default_dir / "meta.json"
            if not _ROOM_ID_RE.match(str(rid)):
                raise ValueError(f"unsafe room id for test harness: {rid!r}")
            return rooms_dir / str(rid) / "meta.json"

        mp.setattr(sqlite_db, "_get_db_path", _db_path)
        mp.setattr(room_meta_module, "get_room_meta_path", _meta_path)
        mp.setattr(room_meta_module, "get_rooms_dir", lambda: rooms_dir)
        mp.setattr(room_meta_module, "get_legacy_db_path", lambda: default_dir / "legacy.db")

        mp.setenv("IF_GLOBAL_STUDIO_DB", str(self.base / "global_studio.db"))
        mp.setenv("IF_AUTH_REQUIRED", "1")
        mp.setenv("IF_AUTH_SECRET", self.auth_secret)
        mp.setenv("IF_ADMIN_TOKEN", self.admin_token)
        mp.delenv("IF_AUTH_TTL_SECONDS", raising=False)
        mp.setenv("IF_GAME_TIME_ENABLED", "true")
        mp.setenv("IF_GAME_EPOCH_UTC", EPOCH.isoformat())
        mp.setenv("IF_SECONDS_PER_GAME_DAY", str(DAY))
        mp.setenv("IF_GAME_TIME_SPEED_MULTIPLIER", "1")
        mp.setenv("IF_HOLIDAY_EVERY_DAYS", "0")
        mp.setenv("IF_HOLIDAY_LENGTH_DAYS", "0")
        mp.setenv("IF_GAME_NOW_UTC", EPOCH.isoformat())
        mp.setenv("IF_NEWS_TIMING_MODE", self.timing_mode)
        from ifrontier.services import news_time as news_time_service

        active_timing_mode = news_time_service.timing_mode()
        if active_timing_mode != self.timing_mode:
            raise AssertionError(
                "RoomTestEnv timing mismatch: requested "
                f"{self.timing_mode!r}, active {active_timing_mode!r}"
            )
        # Controlled test funding for formal onboarding fixtures: bootstrap
        # normally grants server-drawn castes only and rejects explicit
        # initial_cash.  This process-level flag is for the acceptance harness
        # only; it never ships enabled in production.
        mp.setenv("IF_ONBOARDING_TEST_FUNDING", "1")
        for key in (
            "IF_GAME_TIME_PAUSED",
            "IF_GAME_CLOCK_ANCHOR_REAL_UTC",
            "IF_GAME_CLOCK_ANCHOR_LOGICAL_UTC",
            "IF_GAME_CLOCK_ANCHOR_SPEED_MULTIPLIER",
            "IF_TRADING_RATIO",
            "IF_CLOSING_BUFFER_RATIO",
            "IF_SCHEDULER_VERBOSE",
        ):
            mp.delenv(key, raising=False)

    def _install_offline_guards(self) -> None:
        """Disable online model calls and bot reaction adapters (no network)."""

        mp = self.monkeypatch
        mp.setattr(LlmClient, "for_task", staticmethod(lambda **kwargs: None))
        mp.setattr(LlmClient, "from_env", staticmethod(lambda: None))

        from ifrontier.services.commonbot_emergency import CommonBotEmergencyRunner

        async def _no_async(*args: Any, **kwargs: Any) -> list[Any]:
            return []

        def _no_sync(*args: Any, **kwargs: Any) -> list[Any]:
            return []

        mp.setattr(CommonBotEmergencyRunner, "maybe_react", _no_sync)
        mp.setattr(CommonBotEmergencyRunner, "maybe_react_on_market_open", _no_sync)
        mp.setattr(CommonBotEmergencyRunner, "react_to_delivery", _no_async)

        # ``/players/bootstrap`` schedules a background market-cache warm-up in
        # a worker thread.  It is not part of account creation or any economic
        # decision, but it makes extra concurrent SQLite connections while the
        # room's schedulers are writing.  Keep the production bootstrap handler
        # (account creation, initial cash, news-user registration) and skip
        # only that cache warm-up.
        from ifrontier.app import api as api_module

        async def _no_warmup(*args: Any, **kwargs: Any) -> None:
            return None

        mp.setattr(api_module, "_warm_player_bootstrap_data", _no_warmup)

    # -- client lifecycle ----------------------------------------------------

    def _open_client(self) -> None:
        self._client_cm = TestClient(self._app)
        self.client = self._client_cm.__enter__()

    def _close_client(self) -> None:
        for room in list(self._presence):
            self.detach_presence(room)
        if self._client_cm is not None:
            try:
                self._client_cm.__exit__(None, None, None)
            finally:
                self._client_cm = None
                self.client = None

    def _portal_call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        client = self.client
        if client is None or getattr(client, "portal", None) is None:
            raise RuntimeError("TestClient portal is not open")
        return client.portal.call(fn, *args, **kwargs)

    # -- HTTP helpers --------------------------------------------------------

    @staticmethod
    def _assert_safe_room(room: str) -> None:
        if not room or room == "default" or not _ROOM_ID_RE.match(room):
            raise ValueError(
                f"room id {room!r} is not allowed in formal acceptance: use a unique "
                "non-default room id matching [A-Za-z0-9_-]{1,64}"
            )

    def headers(
        self,
        room: str,
        *,
        actor: str | None = None,
        admin: bool = False,
        extra: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        self._assert_safe_room(room)
        out: dict[str, str] = {"X-Room-Id": room}
        if admin:
            out["X-Admin-Token"] = self.admin_token
        if actor is not None:
            out["X-Player-Token"] = self.token(room, actor)
        if extra:
            out.update({str(k): str(v) for k, v in extra.items()})
        return out

    def request(
        self,
        method: str,
        path: str,
        *,
        room: str,
        actor: str | None = None,
        admin: bool = False,
        expect: int | Sequence[int] | None = 200,
        headers: Mapping[str, str] | None = None,
        retries: int | None = None,
        **kwargs: Any,
    ) -> Any:
        """Call the real FastAPI app with the room header and optional token.

        Writes are **not** retried by default: production ``db.transaction()``
        now uses ``BEGIN IMMEDIATE`` (write lock acquired up front, busy_timeout
        applies), so a concurrent scheduler write must serialize instead of
        surfacing ``database is locked``.  Any retry would be visible in
        ``write_retries``; acceptance tests assert it stays empty.
        """

        if self.client is None:
            raise RuntimeError("TestClient is closed")
        merged = self.headers(room, actor=actor, admin=admin, extra=headers)
        attempts = int(retries) if retries is not None else 1
        response = None
        for attempt in range(max(1, attempts)):
            response = getattr(self.client, method.lower())(path, headers=merged, **kwargs)
            if response.status_code != 500 or attempt + 1 >= attempts:
                break
            self.write_retries.append(
                {
                    "path": path,
                    "room": room,
                    "actor": actor,
                    "attempt": attempt + 1,
                    "response": response.text[:200],
                }
            )
            time.sleep(0.25 * (attempt + 1))
        assert response is not None
        if expect is not None:
            allowed = (expect,) if isinstance(expect, int) else tuple(expect)
            if response.status_code not in allowed:
                raise AssertionError(
                    f"{method.upper()} {path} (room={room}, actor={actor}) -> "
                    f"{response.status_code}, expected {allowed}: {response.text[:2000]}"
                )
        return response

    def token(self, room: str, actor: str) -> str:
        """Claim (or reuse) a player's room-bound session token over HTTP."""

        canonical = normalize_actor(actor)
        key = (room, canonical)
        cached = self._tokens.get(key)
        if cached:
            return cached
        resp = self.request(
            "POST",
            "/auth/claim",
            room=room,
            expect=(200, 403, 404),
            json={"actor_id": canonical},
        )
        if resp.status_code != 200:
            raise AssertionError(
                f"could not claim {canonical!r} in room {room}: "
                f"{resp.status_code} {resp.text[:1000]}. Bootstrap the player account first."
            )
        data = resp.json()
        claimed = normalize_actor(data["actor_id"])
        token = str(data["token"])
        self._tokens[(room, claimed)] = token
        self._tokens[key] = token
        return token

    def bootstrap_player(self, room: str, actor: str, initial_cash: float) -> dict[str, Any]:
        """Production onboarding entry: ``POST /players/bootstrap`` (public)."""

        actor_id = normalize_actor(actor)
        player_id = actor_id[len("user:") :] if actor_id.startswith("user:") else actor_id
        # First-time onboarding is public; repeats (or already-created accounts)
        # present the real room token when the harness already claimed it.
        cached = self._tokens.get((room, actor_id))
        extra = {"X-Player-Token": cached} if cached else None
        resp = self.request(
            "POST",
            "/players/bootstrap",
            room=room,
            expect=200,
            headers=extra,
            json={"player_id": player_id, "initial_cash": float(initial_cash)},
        )
        return resp.json()

    def setup_players(self, room: str, funding: Mapping[str, float]) -> None:
        """Bootstrap + claim every player in ``funding`` over production routes."""

        for actor, cash in funding.items():
            self.bootstrap_player(room, actor, float(cash))
        for actor in funding:
            self.token(room, actor)

    # -- room lifecycle ------------------------------------------------------

    def new_room_id(self, tag: str = "room") -> str:
        cleaned = re.sub(r"[^a-zA-Z0-9_\-]", "-", str(tag))[:24] or "room"
        return f"{cleaned}-{uuid4().hex[:10]}"

    def create_room(
        self,
        room_id: str | None = None,
        *,
        tag: str = "room",
        name: str | None = None,
        player_id: str = "user:host",
        settings: Mapping[str, Any] | None = None,
        presence: bool = True,
    ) -> str:
        """Open a fresh room through ``POST /rooms`` (real ``start_room``)."""

        room = room_id or self.new_room_id(tag)
        self._assert_safe_room(room)
        game_settings = default_game_settings()
        if settings:
            game_settings.update({k: v for k, v in dict(settings).items() if v is not None})
        resp = self.request(
            "POST",
            "/rooms",
            room=room,
            expect=200,
            json={
                "room_id": room,
                "player_id": str(player_id),
                "name": name or room,
                "game_settings": game_settings,
            },
        )
        if not room_engine.room_manager.is_room_active(room):
            raise AssertionError(f"POST /rooms did not activate {room}: {resp.text[:1000]}")
        if room not in self._known_rooms:
            self._known_rooms.append(room)
        self._start_steps.setdefault(room, []).append("POST /rooms -> RoomManager.start_room")
        self._apply_pressure_control(room)
        if presence:
            self.attach_presence(room)
        return room

    def start_room(self, room: str, *, presence: bool = True) -> None:
        """Reopen a stopped room through ``POST /rooms/{id}/activate``."""

        self._assert_safe_room(room)
        # Non-default rooms are also auto-activated by the room-context
        # middleware when a request targets an existing inactive room.  The
        # middleware's 2-second activation cooldown is a production rate limit
        # for players; reset it so a test's explicit reopen is never rejected
        # because of a previous test's auto-activation.
        self.monkeypatch.setattr(main_module, "_last_room_activate_at", 0.0, raising=False)
        self.request("POST", f"/rooms/{room}/activate", room=room, expect=200)
        if not room_engine.room_manager.is_room_active(room):
            raise AssertionError(f"activate did not start room {room}")
        if room not in self._known_rooms:
            self._known_rooms.append(room)
        self._start_steps.setdefault(room, []).append("POST /rooms/{id}/activate -> RoomManager.start_room")
        self._apply_pressure_control(room)
        if presence:
            self.attach_presence(room)

    def stop_room(self, room: str, *, detach_presence: bool = False) -> None:
        """Stop a room through ``POST /rooms/{id}/close`` (real ``stop_room``)."""

        self._assert_safe_room(room)
        self.request("POST", f"/rooms/{room}/close", room=room, expect=200)
        if room_engine.room_manager.is_room_active(room):
            raise AssertionError(f"close did not stop room {room}")
        if detach_presence:
            self.detach_presence(room)

    def stop_room_direct(self, room: str) -> None:
        """Call the real ``RoomManager.stop_room`` directly (idempotent stop test).

        ``POST /rooms/{id}/close`` on an already-stopped existing room would
        first auto-activate it in the HTTP room middleware; using the manager
        method directly exercises idempotent stop without that side effect.
        """

        self._assert_safe_room(room)
        self._portal_call(room_engine.room_manager.stop_room, room)
        if room_engine.room_manager.is_room_active(room):
            raise AssertionError(f"stop_room_direct did not stop room {room}")

    def attach_presence(self, room: str, *, timeout: float = 10.0) -> None:
        """Open a real ``/ws/{room}/presence`` connection (human gate)."""

        if room in self._presence:
            return
        if self.client is None:
            raise RuntimeError("TestClient is closed")
        cm = self.client.websocket_connect(f"/ws/{room}/presence")
        cm.__enter__()
        self._presence[room] = cm
        self.wait_until(
            lambda: self.online_count(room) > 0,
            timeout=timeout,
            description=f"presence channel for room {room} to have one online socket",
        )

    def detach_presence(self, room: str) -> None:
        cm = self._presence.pop(room, None)
        if cm is not None:
            with contextlib.suppress(Exception):
                cm.__exit__(None, None, None)

    def online_count(self, room: str) -> int:
        return int(self._portal_call(hub.get_channel_size, "presence", room))

    def _apply_pressure_control(self, room: str) -> None:
        """Suppress random system-news spawn and model bot reactions for the room.

        Production schedulers still run; only unrelated random/model adapters
        are held still so acceptance steps are attributable to player actions.
        Applied while the room has no presence sockets, so the first scheduler
        pass cannot spawn before the timers are pinned.
        """

        engine = room_engine.room_manager.get_room_engine(room)
        if engine is None:
            return
        news_engine = getattr(engine, "news_tick_engine", None)
        if news_engine is not None:
            news_engine._small_news_interval_seconds = 10**12
            news_engine._chain_interval_seconds = 10**12
            news_engine._last_small_news_at = _FAR_FUTURE
            news_engine._last_chain_at = _FAR_FUTURE
            runner = getattr(news_engine, "_commonbot_emergency_runner", None)
            if runner is not None:
                self._silence_runner(runner)
        runner = getattr(engine, "commonbot_emergency_runner", None)
        if runner is not None:
            self._silence_runner(runner)

    @staticmethod
    def _silence_runner(runner: Any) -> None:
        async def _no_async(*args: Any, **kwargs: Any) -> list[Any]:
            return []

        def _no_sync(*args: Any, **kwargs: Any) -> list[Any]:
            return []

        runner.maybe_react = _no_sync
        runner.maybe_react_on_market_open = _no_sync
        runner.react_to_delivery = _no_async

    def restart_server(self, *, rooms: Sequence[str] | None = None) -> list[str]:
        """Simulate a server process restart: stop rooms, drop client, reopen.

        Active rooms are stopped through the production ``/close`` route, all
        thread-local SQLite connections and room-clock caches are dropped, a
        fresh ``TestClient`` (new event loop / portal) is created, and each
        previously active room is reopened through ``/rooms/{id}/activate``.
        Persistent state (SQLite rows, room meta anchors) is what survives.
        """

        target = list(rooms) if rooms is not None else [
            rid for rid in self._known_rooms if room_engine.room_manager.is_room_active(rid)
        ]
        had_presence = {rid: rid in self._presence for rid in target}
        for rid in target:
            if room_engine.room_manager.is_room_active(rid):
                self.stop_room(rid)
        self._close_client()
        self.monkeypatch.setattr(main_module, "_last_room_activate_at", 0.0, raising=False)
        for rid in self._known_rooms:
            with contextlib.suppress(Exception):
                sqlite_db.close_connection(rid)
            _refresh_room_override_cache(rid)
        # Tokens are stateless HMACs bound to (room, account), and the same
        # IF_AUTH_SECRET survives a restart, so clients keep their tokens.
        self._open_client()
        for rid in target:
            self.start_room(rid, presence=False)
            if had_presence.get(rid, True):
                self.attach_presence(rid)
        return target

    # -- controlled game clock ----------------------------------------------

    def real_now(self) -> datetime:
        raw = os.environ.get("IF_GAME_NOW_UTC")
        return parse_dt(raw) if raw else EPOCH

    def set_real_now(self, when: datetime | str) -> datetime:
        """Move the harness-controlled real instant (``IF_GAME_NOW_UTC``)."""

        target = parse_dt(when)
        self.monkeypatch.setenv("IF_GAME_NOW_UTC", target.isoformat())
        return target

    def clock_state(self, room: str) -> dict[str, Any]:
        with self.room_scope(room):
            return room_clock_state(room_id=room)

    def set_clock(
        self,
        room: str,
        when: datetime | str,
        *,
        paused: bool | None = None,
        speed: float | None = None,
    ) -> dict[str, Any]:
        """Set the room's logical clock to ``when`` via persisted room anchors.

        The production HTTP surface deliberately has no "set arbitrary time"
        route (设计/23 §3).  Tests use the same persisted anchor fields written by
        pause/resume/speed, which production ``game_time`` reads on every
        decision.  No attestation/contract/evidence service is called here.
        """

        target = parse_dt(when)
        real = self.real_now()
        meta = room_meta_module.load_room_meta(room)
        if meta is None:
            raise AssertionError(f"room meta missing for {room}")
        current_speed = float(meta.game_settings.time_speed_multiplier or 1.0)
        effective_speed = float(speed if speed is not None else current_speed)
        updates: dict[str, Any] = {
            "game_time_enabled": True,
            "game_clock_anchor_real_utc": real.isoformat(),
            "game_clock_anchor_logical_utc": target.isoformat(),
            "game_clock_anchor_speed_multiplier": effective_speed,
        }
        if speed is not None:
            updates["time_speed_multiplier"] = effective_speed
        if paused is not None:
            updates["game_time_paused"] = bool(paused)
        room_meta_module.create_or_update_room_meta(
            room_id=room,
            player_id=meta.player_id or "UNKNOWN",
            game_settings=updates,
        )
        return self.clock_state(room)

    def advance_clock(self, room: str, seconds: float | timedelta) -> dict[str, Any]:
        """Jump the room's logical clock forward by ``seconds`` (no wall wait)."""

        delta = seconds.total_seconds() if isinstance(seconds, timedelta) else float(seconds)
        current = parse_dt(self.clock_state(room)["logical_now_utc"])
        return self.set_clock(room, current + timedelta(seconds=delta))

    def pause_clock(self, room: str) -> dict[str, Any]:
        """Pause via real admin clock route ``POST /admin/clock/pause``."""

        resp = self.request("POST", "/admin/clock/pause", room=room, admin=True, expect=200)
        return resp.json()

    def resume_clock(self, room: str) -> dict[str, Any]:
        """Resume via real admin clock route ``POST /admin/clock/resume``."""

        resp = self.request("POST", "/admin/clock/resume", room=room, admin=True, expect=200)
        return resp.json()

    def set_clock_speed(self, room: str, multiplier: float) -> dict[str, Any]:
        """Change speed via real admin clock route ``POST /admin/clock/speed``."""

        resp = self.request(
            "POST",
            "/admin/clock/speed",
            room=room,
            admin=True,
            expect=200,
            json={"multiplier": float(multiplier)},
        )
        return resp.json()


    # -- scheduler / wiring introspection -----------------------------------

    def engine(self, room: str) -> Any:
        engine = room_engine.room_manager.get_room_engine(room)
        if engine is None:
            raise AssertionError(f"room {room} is not active")
        return engine

    def scheduler_state(self, room: str) -> dict[str, Any]:
        engine = self.engine(room)
        out: dict[str, Any] = {}
        for name in (
            "contract_scheduler",
            "news_scheduler",
            "market_session_scheduler",
            "market_maker_scheduler",
            "hosting_scheduler",
            "victory_scheduler",
        ):
            sched = getattr(engine, name, None)
            task = getattr(sched, "_task", None) if sched is not None else None
            out[name] = {
                "present": sched is not None,
                "task_done": (task.done() if task is not None else None),
                "last_tick_stats": dict(getattr(sched, "last_tick_stats", {}) or {}) if sched is not None else {},
                "last_attestation_stats": dict(getattr(sched, "last_attestation_stats", {}) or {})
                if sched is not None
                else {},
            }
        return out

    def assert_production_schedulers_running(self, room: str) -> dict[str, Any]:
        """Assert all production scheduler loops were actually started."""

        if not room_engine.room_manager.is_room_active(room):
            raise AssertionError(f"room {room} is not active")
        state = self.scheduler_state(room)
        for name, info in state.items():
            if not info["present"]:
                raise AssertionError(f"scheduler {name} missing on room {room}")
            if info["task_done"] is not False:
                raise AssertionError(
                    f"scheduler {name} on room {room} is not running: task_done={info['task_done']}"
                )
        return state

    def assert_attestation_wired(self, room: str) -> None:
        """Assert the room engine exposes the shared attestation/evidence services."""

        engine = self.engine(room)
        att = getattr(engine, "attestation_service", None)
        ev = getattr(engine, "news_evidence_service", None)
        if att is None or ev is None:
            raise AssertionError(
                f"room {room} engine lacks attestation_service/news_evidence_service "
                f"(att={att!r}, evidence={ev!r})"
            )
        scheduler = getattr(engine, "contract_scheduler", None)
        if scheduler is None or getattr(scheduler, "_attestation_service", None) is not att:
            raise AssertionError(
                f"room {room} contract scheduler is not wired to the room attestation service"
            )

    def assert_stopped(self, room: str, engine: Any | None = None) -> None:
        """Assert stop produced no active engine and no live scheduler tasks."""

        if room_engine.room_manager.is_room_active(room):
            raise AssertionError(f"room {room} is still active")
        if room_engine.room_manager.get_room_engine(room) is not None:
            raise AssertionError(f"room {room} engine is still registered")
        if engine is not None:
            if getattr(engine, "_schedulers_started", False):
                raise AssertionError(f"room {room} engine still marks schedulers started")
            for name in (
                "contract_scheduler",
                "news_scheduler",
                "market_session_scheduler",
                "market_maker_scheduler",
                "hosting_scheduler",
                "victory_scheduler",
            ):
                if getattr(engine, name, None) is not None:
                    raise AssertionError(f"room {room} still retains {name} after stop")


    # -- readable records ----------------------------------------------------

    def record(self, *, name: str, room: str) -> ReadableRecord:
        rec = ReadableRecord(self, name=name, room=room)
        self._records[name] = rec
        return rec

    # -- teardown ------------------------------------------------------------

    def teardown(self) -> None:
        errors: list[str] = []
        for rec_name, rec in list(self._records.items()):
            if rec.saved_paths is not None:
                continue
            try:
                rec.save(output_dir=self.records_dir)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"record {rec_name}: {type(exc).__name__}: {exc}")
        try:
            for room in list(self._presence):
                self.detach_presence(room)
            if self.client is not None:
                for room in list(self._known_rooms):
                    if room_engine.room_manager.is_room_active(room):
                        try:
                            self.request("POST", f"/rooms/{room}/close", room=room, expect=(200, 404))
                        except Exception:
                            pass
        finally:
            self._close_client()
        for room in list(self._known_rooms):
            with contextlib.suppress(Exception):
                sqlite_db.close_connection(room)
            with contextlib.suppress(Exception):
                _refresh_room_override_cache(room)
        for key in list(hub._channels):
            if any(key.startswith(f"room:{room}:") for room in self._known_rooms):
                hub._channels.pop(key, None)
        # Any room we created must be gone from the manager.
        for room in self._known_rooms:
            if room_engine.room_manager.is_room_active(room):
                errors.append(f"room {room} still active after teardown")
        other_after = {
            rid for rid in room_engine.room_manager.get_active_rooms() if rid != "default"
        }
        others = sorted(other_after - set(self._known_rooms))
        if set(others) != set(self._other_active_before):
            errors.append(
                "other active rooms changed during test: "
                f"before={sorted(self._other_active_before)} after={others}"
            )
        try:
            self.assert_real_data_untouched()
        except AssertionError as exc:
            errors.append(str(exc))
        if errors:
            raise AssertionError("room harness teardown failed: " + "; ".join(errors))


# ---------------------------------------------------------------------------
# Pytest fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def room_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolated formal-room acceptance environment.

    The fixture is intentionally a regular function-scoped fixture: every test
    gets a fresh tmp directory, fresh auth secret, fresh room ids and a fresh
    TestClient.  Use ``room_env.create_room(...)`` to open a room; it goes
    through the production HTTP + RoomManager path.
    """

    env = RoomTestEnv(tmp_path, monkeypatch)
    try:
        yield env
    finally:
        env.teardown()



__all__ = [
    "DAY",
    "EPOCH",
    "ReadableRecord",
    "RecordStep",
    "RoomTestEnv",
    "day",
    "default_game_settings",
    "diff_snapshots",
    "event_key",
    "event_member",
    "iso",
    "normalize_actor",
    "parse_dt",
    "room_env",
    "snapshot_real_data",
]
