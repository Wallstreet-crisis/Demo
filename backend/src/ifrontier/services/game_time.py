from __future__ import annotations

import os
import time as _time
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

    return GameTimeConfig(
        enabled=enabled,
        epoch_utc=epoch,
        seconds_per_game_day=seconds_per_game_day,
        trading_ratio=trading_ratio,
        closing_buffer_ratio=closing_ratio,
        holiday_every_days=holiday_every_days,
        holiday_length_days=holiday_length_days,
        time_speed_multiplier=time_speed_multiplier,
    )


@dataclass(frozen=True)
class GameTimeSnapshot:
    real_now_utc: datetime
    game_day_index: int
    seconds_into_day: int


def game_time_now(*, cfg: GameTimeConfig, real_now_utc: datetime | None = None) -> GameTimeSnapshot:
    now = real_now_utc
    if now is None:
        override = os.getenv("IF_GAME_NOW_UTC")
        if override:
            dt = _parse_epoch_utc(override)
            if dt is not None:
                now = dt

    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)

    delta = now - cfg.epoch_utc
    real_seconds = delta.total_seconds()
    if real_seconds < 0:
        real_seconds = 0

    # 时间加速：游戏时钟 = 真实流逝时间 × 倍率
    multiplier = float(getattr(cfg, "time_speed_multiplier", None) or 1.0)
    total_seconds = int(real_seconds * multiplier)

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
    elapsed = (snapshot.real_now_utc - cfg.epoch_utc).total_seconds()
    if elapsed < 0:
        elapsed = 0.0
    return cfg.epoch_utc + timedelta(seconds=elapsed * float(cfg.time_speed_multiplier))


def economic_now(
    *, cfg: GameTimeConfig | None = None, real_now_utc: datetime | None = None
) -> datetime:
    """Convenience wrapper using the current room's configuration."""
    return game_time_logical_now(
        cfg=cfg if cfg is not None else load_game_time_config_from_env(),
        real_now_utc=real_now_utc,
    )


def is_holiday(*, cfg: GameTimeConfig, day_index: int) -> bool:
    if cfg.holiday_every_days <= 0 or cfg.holiday_length_days <= 0:
        return False

    cycle = cfg.holiday_every_days + cfg.holiday_length_days
    pos = int(day_index) % int(cycle)
    return pos >= cfg.holiday_every_days
