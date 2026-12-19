"""Timing configuration and deterministic delay sampling for news time work.

Every value is read from the environment on demand (never cached at import) so
tests can pin ``IF_NEWS_TIMING_MODE=legacy`` or override a delay after modules
were imported.  Defaults follow 设计/25 §3 and 设计/27 §2.3.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ifrontier.core.logger import get_logger

_log = get_logger(__name__)

# Task kind names.  Modules may add their own kinds and pass explicit
# ``delay_seconds``/``due_at``; the names below have built-in delay ranges.
KIND_REACTION_BOT_BROADCAST = "NEWS_REACTION_BOT_BROADCAST"
KIND_REACTION_BOT_DELIVERY = "NEWS_REACTION_BOT_DELIVERY"
KIND_REACTION_MM = "NEWS_REACTION_MM"
KIND_PROPAGATION_FORWARD = "NEWS_PROPAGATION_FORWARD"
KIND_PROPAGATION_DELIVER = "NEWS_PROPAGATION_DELIVER"
KIND_PROMOTION_BATCH = "NEWS_PROMOTION_BATCH"
KIND_INSPECTION_COMPLETE = "NEWS_INSPECTION_COMPLETE"
KIND_LIFECYCLE = "NEWS_LIFECYCLE"
KIND_ECONOMY_RELEASE = "NEWS_ECONOMY_RELEASE"

REACTION_KINDS = frozenset(
    {KIND_REACTION_BOT_BROADCAST, KIND_REACTION_BOT_DELIVERY, KIND_REACTION_MM}
)

# Delay ranges in 1x in-game seconds.
_DEFAULT_RANGES = {
    "transfer": (3, 6),
    "promote_first": (6, 10),
    "promote_interval": (12, 20),
    "natural_forward": (14, 32),
    "mm_guidance": (8, 15),
    "bot_reaction": (12, 24),
    "bot_slow_reaction": (28, 55),
    "inspection": (6, 12),
}
_DEFAULT_ENV_PAIRS = {
    "transfer": ("IF_NEWS_TRANSFER_DELAY_MIN", "IF_NEWS_TRANSFER_DELAY_MAX"),
    "promote_first": (
        "IF_NEWS_PROMOTE_FIRST_DELAY_MIN",
        "IF_NEWS_PROMOTE_FIRST_DELAY_MAX",
    ),
    "promote_interval": (
        "IF_NEWS_PROMOTE_BATCH_INTERVAL_MIN",
        "IF_NEWS_PROMOTE_BATCH_INTERVAL_MAX",
    ),
    "natural_forward": (
        "IF_NEWS_NATURAL_FORWARD_DELAY_MIN",
        "IF_NEWS_NATURAL_FORWARD_DELAY_MAX",
    ),
    "mm_guidance": ("IF_NEWS_MM_GUIDANCE_DELAY_MIN", "IF_NEWS_MM_GUIDANCE_DELAY_MAX"),
    "bot_reaction": (
        "IF_NEWS_BOT_REACTION_DELAY_MIN",
        "IF_NEWS_BOT_REACTION_DELAY_MAX",
    ),
    "bot_slow_reaction": (
        "IF_NEWS_BOT_SLOW_REACTION_DELAY_MIN",
        "IF_NEWS_BOT_SLOW_REACTION_DELAY_MAX",
    ),
    "inspection": ("IF_NEWS_INSPECTION_DELAY_MIN", "IF_NEWS_INSPECTION_DELAY_MAX"),
}


@dataclass(frozen=True)
class NewsTimingConfig:
    timing_mode: str
    transfer_delay: tuple[int, int]
    promote_first_delay: tuple[int, int]
    promote_batch_interval: tuple[int, int]
    promote_batches: int
    natural_forward_delay: tuple[int, int]
    mm_guidance_delay: tuple[int, int]
    bot_reaction_delay: tuple[int, int]
    bot_slow_reaction_delay: tuple[int, int]
    inspection_delay: tuple[int, int]
    flash_window_seconds: int
    natural_window_seconds: int
    read_protection_seconds: int
    reaction_expiry_seconds: int
    task_lease_seconds: int
    task_retry_delay_seconds: int
    task_max_attempts: int
    task_batch_limit: int


def _env_raw(name: str) -> str:
    return str(os.getenv(name) or "").strip()


def _env_int(name: str, default: int) -> int:
    raw = _env_raw(name)
    if not raw:
        return int(default)
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        _log.warning("news_time: invalid %s=%r; using %s", name, raw, default)
        return int(default)


def _env_pair(key: str) -> tuple[int, int]:
    lo_name, hi_name = _DEFAULT_ENV_PAIRS[key]
    dl, dh = _DEFAULT_RANGES[key]
    lo = _env_int(lo_name, dl)
    hi = _env_int(hi_name, dh)
    if lo < 0:
        lo = 0
    if hi < 0:
        hi = 0
    if lo > hi:
        _log.warning(
            "news_time: %s=%s exceeds %s=%s; using defaults %s-%s",
            lo_name, lo, hi_name, hi, dl, dh,
        )
        lo, hi = dl, dh
    return lo, hi


def timing_mode() -> str:
    """Current timing mode: ``timed`` (default) or ``legacy`` (old immediate path).

    Read on every call so old tests may pin ``IF_NEWS_TIMING_MODE=legacy`` in a
    fixture after importing modules.  ``immediate`` is an alias for ``legacy``.
    """
    raw = _env_raw("IF_NEWS_TIMING_MODE").lower()
    if raw in {"legacy", "immediate", "immediate_legacy"}:
        return "legacy"
    if raw in {"", "timed", "time", "delayed"}:
        return "timed"
    _log.warning("news_time: unknown IF_NEWS_TIMING_MODE=%r; using timed", raw)
    return "timed"


def is_timed_mode() -> bool:
    return timing_mode() == "timed"


def load_timing_config() -> NewsTimingConfig:
    """Read and validate every timing parameter from the environment."""
    reaction_expiry = _env_int("IF_NEWS_REACTION_EXPIRY_SECONDS", 0)
    return NewsTimingConfig(
        timing_mode=timing_mode(),
        transfer_delay=_env_pair("transfer"),
        promote_first_delay=_env_pair("promote_first"),
        promote_batch_interval=_env_pair("promote_interval"),
        promote_batches=max(1, _env_int("IF_NEWS_PROMOTE_BATCHES", 3)),
        natural_forward_delay=_env_pair("natural_forward"),
        mm_guidance_delay=_env_pair("mm_guidance"),
        bot_reaction_delay=_env_pair("bot_reaction"),
        bot_slow_reaction_delay=_env_pair("bot_slow_reaction"),
        inspection_delay=_env_pair("inspection"),
        flash_window_seconds=max(0, _env_int("IF_NEWS_FLASH_WINDOW_SECONDS", 90)),
        natural_window_seconds=max(0, _env_int("IF_NEWS_NATURAL_WINDOW_SECONDS", 180)),
        read_protection_seconds=max(0, _env_int("IF_NEWS_READ_PROTECTION_SECONDS", 15)),
        reaction_expiry_seconds=max(0, reaction_expiry),
        task_lease_seconds=max(1, _env_int("IF_NEWS_TASK_LEASE_SECONDS", 30)),
        task_retry_delay_seconds=max(1, _env_int("IF_NEWS_TASK_RETRY_DELAY_SECONDS", 2)),
        task_max_attempts=max(1, _env_int("IF_NEWS_TASK_MAX_ATTEMPTS", 3)),
        task_batch_limit=max(1, _env_int("IF_NEWS_TASK_BATCH_LIMIT", 64)),
    )


def flash_window_seconds() -> int:
    return load_timing_config().flash_window_seconds


def natural_window_seconds() -> int:
    return load_timing_config().natural_window_seconds


def read_protection_seconds() -> int:
    return load_timing_config().read_protection_seconds


def promotion_batch_count() -> int:
    return load_timing_config().promote_batches


def reaction_expiry_seconds() -> int:
    """Optional automatic reaction-task expiry; ``0`` means "no expiry"."""
    return load_timing_config().reaction_expiry_seconds


def room_clock_paused() -> bool:
    """Whether the current room's game clock is paused.

    Paused rooms freeze propagation, promotion/suppression deadlines,
    inspection timers and bot countdowns (设计/25 §3).  A failed lookup is
    treated as "not paused" so a broken optional read cannot wedge the queue.
    """
    try:
        from ifrontier.services.game_time import load_game_time_config_from_env

        return bool(load_game_time_config_from_env().paused)
    except Exception:  # noqa: BLE001 - never let pause probing break scheduling
        return False


# ---------------------------------------------------------------------------
# Deterministic delay sampling
# ---------------------------------------------------------------------------

def _range_for(
    kind: str, cfg: NewsTimingConfig, *, slow: bool = False, batch_index: int | None = None
) -> tuple[int, int]:
    if kind == KIND_REACTION_BOT_BROADCAST or kind == KIND_REACTION_BOT_DELIVERY:
        return cfg.bot_slow_reaction_delay if slow else cfg.bot_reaction_delay
    if kind == KIND_REACTION_MM:
        return cfg.mm_guidance_delay
    if kind == KIND_PROPAGATION_FORWARD:
        return cfg.natural_forward_delay
    if kind == KIND_PROPAGATION_DELIVER:
        return cfg.transfer_delay
    if kind == KIND_PROMOTION_BATCH:
        if batch_index is not None and int(batch_index) > 0:
            return cfg.promote_batch_interval
        return cfg.promote_first_delay
    if kind == KIND_INSPECTION_COMPLETE:
        return cfg.inspection_delay
    if kind == KIND_LIFECYCLE:
        return (0, 0)
    raise ValueError(f"no delay range configured for task kind {kind!r}")


def _seed_text(seed: Any) -> str:
    if seed is None:
        return ""
    if isinstance(seed, str):
        return seed
    if isinstance(seed, (int, float)):
        return str(seed)
    return json.dumps(seed, ensure_ascii=False, sort_keys=True, default=str)


def stable_fraction(text: str) -> float:
    """Deterministic [0, 1) draw from text (used for attention pre-rolls)."""
    digest = hashlib.sha256(str(text).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def sample_delay(
    kind: str,
    seed: Any,
    *,
    slow: bool = False,
    batch_index: int | None = None,
) -> int:
    """Deterministic delay in in-game seconds for ``(kind, seed)``.

    SHA-256 over ``"{kind}:{seed}"`` is stable across processes, restarts and
    iteration orders.  Callers persist the sampled value (via ``due_at``) so a
    retry/restart never re-draws it.
    """
    cfg = load_timing_config()
    lo, hi = _range_for(kind, cfg, slow=slow, batch_index=batch_index)
    if hi <= lo:
        return int(lo)
    digest = hashlib.sha256(f"{kind}:{_seed_text(seed)}".encode("utf-8")).digest()
    raw = int.from_bytes(digest[:8], "big")
    return int(lo + (raw % (hi - lo + 1)))


__all__ = [
    "KIND_ECONOMY_RELEASE",
    "KIND_INSPECTION_COMPLETE",
    "KIND_LIFECYCLE",
    "KIND_PROMOTION_BATCH",
    "KIND_PROPAGATION_DELIVER",
    "KIND_PROPAGATION_FORWARD",
    "KIND_REACTION_BOT_BROADCAST",
    "KIND_REACTION_BOT_DELIVERY",
    "KIND_REACTION_MM",
    "NewsTimingConfig",
    "REACTION_KINDS",
    "flash_window_seconds",
    "is_timed_mode",
    "load_timing_config",
    "natural_window_seconds",
    "promotion_batch_count",
    "reaction_expiry_seconds",
    "read_protection_seconds",
    "room_clock_paused",
    "sample_delay",
    "stable_fraction",
    "timing_mode",
]
