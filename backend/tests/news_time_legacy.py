"""Explicit news timing pins for legacy tests (设计 27 §2.3/§7).

The production default is ``IF_NEWS_TIMING_MODE=timed`` (room-clock delayed
reactions/guidance/forwarding).  Old tests that assert the previous immediate
behaviour must opt in explicitly through this module; they must not rely on a
global default.  New timed tests must call :func:`pin_timed` (or construct
``RoomTestEnv(..., timing_mode="timed")``) and assert the active mode via
:func:`assert_timing_mode` / ``news_time.timing_mode()``.

Convention (Lead-approved for task-25):

* old shared fixtures (``RoomTestEnv``, ``market_reaction_support``,
  ``shark_pricing_support``, ``intelligence_balance_support``,
  ``thirteen_lies_support``) default to legacy;
* old self-contained test modules pin legacy through an autouse fixture;
* ``WorldEnv``, ``world_facts_test_support`` and ``world_war_unfilled_support``
  stay neutral;
* new timed tests must explicitly override to ``timed`` and assert it.
"""
from __future__ import annotations

import os
from typing import Any

NEWS_TIMING_MODE_ENV = "IF_NEWS_TIMING_MODE"
LEGACY_MODE = "legacy"
TIMED_MODE = "timed"


def pin_legacy(monkeypatch: Any | None = None) -> str:
    """Pin the old immediate news timing mode for one legacy test."""
    if monkeypatch is not None:
        monkeypatch.setenv(NEWS_TIMING_MODE_ENV, LEGACY_MODE)
    else:
        os.environ[NEWS_TIMING_MODE_ENV] = LEGACY_MODE
    return LEGACY_MODE


def pin_timed(monkeypatch: Any | None = None) -> str:
    """Explicitly pin and verify the new timed mode (required for new tests)."""
    if monkeypatch is not None:
        monkeypatch.setenv(NEWS_TIMING_MODE_ENV, TIMED_MODE)
    else:
        os.environ[NEWS_TIMING_MODE_ENV] = TIMED_MODE
    assert_timing_mode(TIMED_MODE)
    return TIMED_MODE


def assert_timing_mode(expected: str = TIMED_MODE) -> str:
    """Assert the production timing service resolves the expected mode."""
    from ifrontier.services import news_time as news_time_service

    actual = news_time_service.timing_mode()
    if actual != expected:
        raise AssertionError(
            f"news timing mode is {actual!r}, expected {expected!r} "
            f"({NEWS_TIMING_MODE_ENV}={os.environ.get(NEWS_TIMING_MODE_ENV)!r})"
        )
    return actual


def ensure_default_legacy_timing() -> str:
    """Default an unset timing mode to legacy for old shared test helpers.

    Explicit values (e.g. a new timed test setting ``timed`` through
    ``monkeypatch`` before constructing its fixture) are never overwritten.
    """
    if not str(os.environ.get(NEWS_TIMING_MODE_ENV) or "").strip():
        os.environ[NEWS_TIMING_MODE_ENV] = LEGACY_MODE
    return str(os.environ.get(NEWS_TIMING_MODE_ENV) or "")


__all__ = [
    "LEGACY_MODE",
    "NEWS_TIMING_MODE_ENV",
    "TIMED_MODE",
    "assert_timing_mode",
    "ensure_default_legacy_timing",
    "pin_legacy",
    "pin_timed",
]
