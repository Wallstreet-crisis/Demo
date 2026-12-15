from __future__ import annotations

import os
import time as _time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict


def _default_epoch_utc() -> datetime:
    """延迟生成默认纪元，确保每次调用拿到当前时间而非模块加载时的固定值。"""
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class GameTimeConfig:
    enabled: bool
    epoch_utc: datetime
    seconds_per_game_day: int

    trading_ratio: float
    closing_buffer_ratio: float

    holiday_every_days: int
    holiday_length_days: int

    # 时间加速倍率：游戏时钟相对真实时间流逝的倍数（1.0 = 实时）。
    time_speed_multiplier: float = 1.0
    # 连续逻辑时钟锚点：切换倍率/暂停/恢复时保留当前逻辑时刻，避免重算历史。
    anchor_real_utc: datetime | None = None
    anchor_logical_utc: datetime | None = None
    anchor_speed_multiplier: float | None = None
    # 房间暂停：暂停期间经济时钟与游戏日/秒保持冻结。
    paused: bool = False


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    v = value.strip().lower()
    if v in {"1", "true", "yes", "y", "on"}:
        return True
    if v in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _parse_epoch_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def parse_time_utc(value: object, *, name: str = "timestamp") -> datetime:
    """Parse an ISO timestamp for economic comparisons, rejecting invalid values.

    ``Z``/explicit offsets are preserved, legacy naive timestamps are treated as
    UTC for backwards compatibility, and malformed values raise instead of
    being treated as "due now".
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError(f"invalid {name}") from exc
    else:
        raise ValueError(f"invalid {name}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# 房间级时间配置读取缓存（避免每个 tick 都重读 meta.json）
_ROOM_OVERRIDE_CACHE: Dict[str, tuple[float, Dict[str, Any]]] = {}
_ROOM_OVERRIDE_TTL = 2.0


def _room_time_overrides() -> Dict[str, Any]:
    """读取当前房间的 game_settings 时间覆盖项（房间隔离，不影响其他房间）。"""
    try:
        from ifrontier.infra.sqlite.db import room_id_var
        from ifrontier.app.room_meta import load_room_meta
        room_id = room_id_var.get()
        if not room_id:
            return {}
        now = _time.monotonic()
        cache_hit = _ROOM_OVERRIDE_CACHE.get(room_id)
        if cache_hit and (now - cache_hit[0]) < _ROOM_OVERRIDE_TTL:
            return cache_hit[1]
        meta = load_room_meta(room_id)
        overrides: Dict[str, Any] = {}
        if meta is not None and meta.game_settings is not None:
            gs = meta.game_settings
            if gs.seconds_per_game_day is not None:
                overrides["seconds_per_game_day"] = int(gs.seconds_per_game_day)
            if gs.time_speed_multiplier is not None:
                overrides["time_speed_multiplier"] = float(gs.time_speed_multiplier)
            if gs.game_time_enabled is not None:
                overrides["enabled"] = bool(gs.game_time_enabled)
            if gs.game_epoch_utc:
                overrides["epoch_utc"] = str(gs.game_epoch_utc)
            if gs.trading_ratio is not None:
                overrides["trading_ratio"] = float(gs.trading_ratio)
            if gs.closing_buffer_ratio is not None:
                overrides["closing_buffer_ratio"] = float(gs.closing_buffer_ratio)
            if gs.holiday_every_days is not None:
                overrides["holiday_every_days"] = int(gs.holiday_every_days)
            if gs.holiday_length_days is not None:
                overrides["holiday_length_days"] = int(gs.holiday_length_days)
            if gs.game_time_paused is not None:
                overrides["paused"] = bool(gs.game_time_paused)
            if gs.game_clock_anchor_real_utc:
                overrides["anchor_real_utc"] = str(gs.game_clock_anchor_real_utc)
            if gs.game_clock_anchor_logical_utc:
                overrides["anchor_logical_utc"] = str(gs.game_clock_anchor_logical_utc)
            if gs.game_clock_anchor_speed_multiplier is not None:
                overrides["anchor_speed_multiplier"] = float(
                    gs.game_clock_anchor_speed_multiplier
                )
        _ROOM_OVERRIDE_CACHE[room_id] = (now, overrides)
        return overrides
    except Exception:
        return {}


def _refresh_room_override_cache(room_id: str) -> None:
    """房间 meta 更新时使其时间覆盖项立即失效。"""
    _ROOM_OVERRIDE_CACHE.pop(room_id, None)


def load_game_time_config_from_env() -> GameTimeConfig:
    overrides = _room_time_overrides()

    enabled = _parse_bool(os.getenv("IF_GAME_TIME_ENABLED"), default=False)
    if "enabled" in overrides:
        enabled = bool(overrides["enabled"])

    epoch = _parse_epoch_utc(overrides.get("epoch_utc") or os.getenv("IF_GAME_EPOCH_UTC"))
    if epoch is None and enabled:
        from ifrontier.infra.sqlite.db import get_connection
        try:
            conn = get_connection()
            row = conn.execute("SELECT value FROM game_meta WHERE key = 'epoch_utc'").fetchone()
            if row:
                epoch = _parse_epoch_utc(row[0])
        except Exception:
            epoch = None

    if epoch is None:
        epoch = _default_epoch_utc()

        # Persist if enabled
        if enabled:
            from ifrontier.infra.sqlite.db import get_connection
            try:
                conn = get_connection()
                with conn:
                    conn.execute("INSERT OR REPLACE INTO game_meta(key, value) VALUES ('epoch_utc', ?)", (epoch.isoformat(),))
            except Exception:
                pass

    seconds_per_game_day = int(overrides.get("seconds_per_game_day") or os.getenv("IF_SECONDS_PER_GAME_DAY") or "120")
    if seconds_per_game_day <= 0:
        seconds_per_game_day = 1200

    time_speed_multiplier = float(overrides.get("time_speed_multiplier") or os.getenv("IF_GAME_TIME_SPEED_MULTIPLIER") or "1.0")
    if time_speed_multiplier <= 0:
        time_speed_multiplier = 1.0

    trading_ratio = float(overrides.get("trading_ratio") or os.getenv("IF_TRADING_RATIO") or "0.85")
    closing_ratio = float(overrides.get("closing_buffer_ratio") or os.getenv("IF_CLOSING_BUFFER_RATIO") or "0.15")
    if trading_ratio <= 0 or closing_ratio <= 0 or abs((trading_ratio + closing_ratio) - 1.0) > 1e-6:
        trading_ratio, closing_ratio = 0.85, 0.15

    holiday_every_days = int(overrides.get("holiday_every_days") or os.getenv("IF_HOLIDAY_EVERY_DAYS") or "6")
    holiday_length_days = int(overrides.get("holiday_length_days") or os.getenv("IF_HOLIDAY_LENGTH_DAYS") or "1")
    if holiday_every_days < 0:
        holiday_every_days = 0
    if holiday_length_days < 0:
        holiday_length_days = 0

    paused = _parse_bool(os.getenv("IF_GAME_TIME_PAUSED"), default=False)
    if "paused" in overrides:
        paused = bool(overrides["paused"])
    anchor_real = _parse_epoch_utc(
        str(
            overrides.get("anchor_real_utc")
            or os.getenv("IF_GAME_CLOCK_ANCHOR_REAL_UTC")
            or ""
        )
    )
    anchor_logical = _parse_epoch_utc(
        str(
            overrides.get("anchor_logical_utc")
            or os.getenv("IF_GAME_CLOCK_ANCHOR_LOGICAL_UTC")
            or ""
        )
    )
    anchor_speed_raw = overrides.get("anchor_speed_multiplier")
    if anchor_speed_raw is None:
        anchor_speed_raw = os.getenv("IF_GAME_CLOCK_ANCHOR_SPEED_MULTIPLIER")
    try:
        anchor_speed_multiplier = (
            float(anchor_speed_raw) if anchor_speed_raw not in (None, "") else None
        )
    except (TypeError, ValueError):
        anchor_speed_multiplier = None
    if anchor_speed_multiplier is not None and not (anchor_speed_multiplier > 0):
        anchor_speed_multiplier = None

    return GameTimeConfig(
        enabled=enabled,
        epoch_utc=epoch,
        seconds_per_game_day=seconds_per_game_day,
        trading_ratio=trading_ratio,
        closing_buffer_ratio=closing_ratio,
        holiday_every_days=holiday_every_days,
        holiday_length_days=holiday_length_days,
        time_speed_multiplier=time_speed_multiplier,
        anchor_real_utc=anchor_real,
        anchor_logical_utc=anchor_logical,
        anchor_speed_multiplier=anchor_speed_multiplier,
        paused=paused,
    )


@dataclass(frozen=True)
class GameTimeSnapshot:
    real_now_utc: datetime
    game_day_index: int
    seconds_into_day: int


def _resolve_real_now_utc(real_now_utc: datetime | str | None = None) -> datetime:
    if real_now_utc is not None:
        return parse_time_utc(real_now_utc, name="real_now_utc")
    override = os.getenv("IF_GAME_NOW_UTC")
    if override:
        dt = _parse_epoch_utc(override)
        if dt is not None:
            return dt
    return datetime.now(timezone.utc)


def _logical_from_real(cfg: GameTimeConfig, real_now_utc: datetime) -> datetime:
    """Continuous logical clock anchored at the last pause/resume/speed change."""
    if cfg.paused and cfg.anchor_logical_utc is not None:
        return cfg.anchor_logical_utc
    anchor_real = cfg.anchor_real_utc or cfg.epoch_utc
    anchor_logical = cfg.anchor_logical_utc or cfg.epoch_utc
    if real_now_utc < anchor_real:
        return anchor_logical
    elapsed = (real_now_utc - anchor_real).total_seconds()
    multiplier = float(
        cfg.anchor_speed_multiplier
        if cfg.anchor_speed_multiplier is not None
        else (getattr(cfg, "time_speed_multiplier", None) or 1.0)
    )
    return anchor_logical + timedelta(seconds=elapsed * multiplier)


def game_time_now(*, cfg: GameTimeConfig, real_now_utc: datetime | None = None) -> GameTimeSnapshot:
    now = _resolve_real_now_utc(real_now_utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)

    if cfg.enabled:
        logical = _logical_from_real(cfg, now)
        total_seconds = int((logical - cfg.epoch_utc).total_seconds())
    else:
        real_seconds = max(0.0, (now - cfg.epoch_utc).total_seconds())
        multiplier = float(getattr(cfg, "time_speed_multiplier", None) or 1.0)
        total_seconds = int(real_seconds * multiplier)
    if total_seconds < 0:
        total_seconds = 0

    day = total_seconds // cfg.seconds_per_game_day
    sec = total_seconds % cfg.seconds_per_game_day
    return GameTimeSnapshot(real_now_utc=now, game_day_index=int(day), seconds_into_day=int(sec))


def game_time_logical_now(
    *, cfg: GameTimeConfig, real_now_utc: datetime | None = None
) -> datetime:
    """Return the room's economic clock (logical UTC) for one decision.

    With game time disabled the wall clock is the room clock.  With game time
    enabled, elapsed real seconds since the room epoch are scaled by
    ``time_speed_multiplier``.  A wall clock before the epoch is clamped to the
    epoch so a clock rollback can never move an obligation into the past.
    """
    snapshot = game_time_now(cfg=cfg, real_now_utc=real_now_utc)
    if not cfg.enabled:
        return snapshot.real_now_utc
    return _logical_from_real(cfg, snapshot.real_now_utc)


def economic_now(
    *, cfg: GameTimeConfig | None = None, real_now_utc: datetime | None = None
) -> datetime:
    """Convenience wrapper using the current room's configuration."""
    return game_time_logical_now(
        cfg=cfg if cfg is not None else load_game_time_config_from_env(),
        real_now_utc=real_now_utc,
    )


def _current_room_id(room_id: str | None = None) -> str:
    if room_id:
        return str(room_id)
    from ifrontier.infra.sqlite.db import room_id_var

    return str(room_id_var.get() or "default")


@contextmanager
def _room_scope(room_id: str):
    from ifrontier.infra.sqlite.db import room_id_var

    token = room_id_var.set(room_id)
    try:
        yield
    finally:
        room_id_var.reset(token)


def room_clock_state(
    *, room_id: str | None = None, real_now_utc: datetime | str | None = None
) -> Dict[str, Any]:
    room = _current_room_id(room_id)
    with _room_scope(room):
        cfg = load_game_time_config_from_env()
        real = _resolve_real_now_utc(real_now_utc)
        logical = game_time_logical_now(cfg=cfg, real_now_utc=real)
        snapshot = game_time_now(cfg=cfg, real_now_utc=real)
        return {
            "room_id": room,
            "game_time_enabled": bool(cfg.enabled),
            "time_speed_multiplier": float(cfg.time_speed_multiplier),
            "paused": bool(cfg.paused),
            "anchor_real_utc": (
                cfg.anchor_real_utc.isoformat() if cfg.anchor_real_utc is not None else None
            ),
            "anchor_logical_utc": (
                cfg.anchor_logical_utc.isoformat()
                if cfg.anchor_logical_utc is not None
                else None
            ),
            "anchor_speed_multiplier": (
                float(cfg.anchor_speed_multiplier)
                if cfg.anchor_speed_multiplier is not None
                else None
            ),
            "real_now_utc": real.isoformat(),
            "logical_now_utc": logical.isoformat(),
            "game_day_index": int(snapshot.game_day_index),
            "seconds_into_day": int(snapshot.seconds_into_day),
        }


def pause_room_clock(
    *, room_id: str | None = None, real_now_utc: datetime | str | None = None
) -> Dict[str, Any]:
    """Freeze the room's economic clock at the current logical instant."""
    room = _current_room_id(room_id)
    with _room_scope(room):
        from ifrontier.app.room_meta import create_or_update_room_meta, load_room_meta

        meta = load_room_meta(room)
        if meta is None:
            raise ValueError("room metadata not found")
        cfg = load_game_time_config_from_env()
        if not cfg.enabled:
            raise ValueError("game time must be enabled to pause")
        real = _resolve_real_now_utc(real_now_utc)
        if cfg.paused:
            return room_clock_state(room_id=room, real_now_utc=real)
        logical = _logical_from_real(cfg, real)
        effective_speed = float(
            cfg.anchor_speed_multiplier
            if cfg.anchor_speed_multiplier is not None
            else cfg.time_speed_multiplier
        )
        create_or_update_room_meta(
            room_id=room,
            player_id=meta.player_id or "UNKNOWN",
            game_settings={
                "game_time_paused": True,
                "game_clock_anchor_real_utc": real.isoformat(),
                "game_clock_anchor_logical_utc": logical.isoformat(),
                "game_clock_anchor_speed_multiplier": effective_speed,
            },
        )
        return room_clock_state(room_id=room, real_now_utc=real)


def resume_room_clock(
    *, room_id: str | None = None, real_now_utc: datetime | str | None = None
) -> Dict[str, Any]:
    """Resume a paused clock, excluding the paused real duration from elapsed time."""
    room = _current_room_id(room_id)
    with _room_scope(room):
        from ifrontier.app.room_meta import create_or_update_room_meta, load_room_meta

        meta = load_room_meta(room)
        if meta is None:
            raise ValueError("room metadata not found")
        cfg = load_game_time_config_from_env()
        if not cfg.enabled:
            raise ValueError("game time must be enabled to resume")
        real = _resolve_real_now_utc(real_now_utc)
        if not cfg.paused:
            return room_clock_state(room_id=room, real_now_utc=real)
        logical = _logical_from_real(cfg, real)
        effective_speed = float(
            cfg.anchor_speed_multiplier
            if cfg.anchor_speed_multiplier is not None
            else cfg.time_speed_multiplier
        )
        create_or_update_room_meta(
            room_id=room,
            player_id=meta.player_id or "UNKNOWN",
            game_settings={
                "game_time_paused": False,
                "game_clock_anchor_real_utc": real.isoformat(),
                "game_clock_anchor_logical_utc": logical.isoformat(),
                "game_clock_anchor_speed_multiplier": effective_speed,
            },
        )
        return room_clock_state(room_id=room, real_now_utc=real)


def set_room_clock_speed(
    multiplier: float,
    *,
    room_id: str | None = None,
    real_now_utc: datetime | str | None = None,
) -> Dict[str, Any]:
    """Change speed without rewriting history: anchor at the current logical instant."""
    room = _current_room_id(room_id)
    try:
        speed = float(multiplier)
    except (TypeError, ValueError) as exc:
        raise ValueError("multiplier must be a finite number > 0") from exc
    if not (speed > 0) or speed != speed or speed in (float("inf"), float("-inf")):
        raise ValueError("multiplier must be a finite number > 0")
    with _room_scope(room):
        from ifrontier.app.room_meta import create_or_update_room_meta, load_room_meta

        meta = load_room_meta(room)
        if meta is None:
            raise ValueError("room metadata not found")
        cfg = load_game_time_config_from_env()
        if not cfg.enabled:
            raise ValueError("game time must be enabled to change speed")
        real = _resolve_real_now_utc(real_now_utc)
        logical = _logical_from_real(cfg, real)
        create_or_update_room_meta(
            room_id=room,
            player_id=meta.player_id or "UNKNOWN",
            game_settings={
                "time_speed_multiplier": speed,
                "game_clock_anchor_real_utc": real.isoformat(),
                "game_clock_anchor_logical_utc": logical.isoformat(),
                "game_clock_anchor_speed_multiplier": speed,
            },
        )
        return room_clock_state(room_id=room, real_now_utc=real)


def compute_clock_rebase(
    room_id: str,
    *,
    new_speed: float,
    real_now_utc: datetime | str | None = None,
) -> Dict[str, Any]:
    """Compute anchor fields for a speed change coming from room settings."""
    with _room_scope(_current_room_id(room_id)):
        _refresh_room_override_cache(room_id)
        cfg = load_game_time_config_from_env()
        if not cfg.enabled:
            return {}
        real = _resolve_real_now_utc(real_now_utc)
        logical = _logical_from_real(cfg, real)
        return {
            "game_clock_anchor_real_utc": real.isoformat(),
            "game_clock_anchor_logical_utc": logical.isoformat(),
            "game_clock_anchor_speed_multiplier": float(new_speed),
        }


def is_holiday(*, cfg: GameTimeConfig, day_index: int) -> bool:
    if cfg.holiday_every_days <= 0 or cfg.holiday_length_days <= 0:
        return False

    cycle = cfg.holiday_every_days + cfg.holiday_length_days
    pos = int(day_index) % int(cycle)
    return pos >= cfg.holiday_every_days
