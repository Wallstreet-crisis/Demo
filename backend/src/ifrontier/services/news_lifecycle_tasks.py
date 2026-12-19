"""Optional due-queue handler for ``NEWS_LIFECYCLE`` (read-only checkpoint).

Split out of :mod:`news_lifecycle` to keep both modules below the review line
budget; :mod:`news_time_scheduling.default_handlers` merges ``TIME_TASK_HANDLERS``
from ``news_lifecycle`` (re-exported lazily there).  The handler performs a pure
read-only classification: it never deletes news or mutates a fact, trade,
contract or company state, and no M2-B module enqueues this task on its own.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from ifrontier.services.news_lifecycle import evaluate_variant_lifecycle


# ---------------------------------------------------------------------------
# Optional due-queue handler (read-only; no task is enqueued by this module)
# ---------------------------------------------------------------------------


def handle_lifecycle_task(task: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    """``NEWS_LIFECYCLE`` handler: pure read-only classification, no writes.

    M2-B lifecycle is lazy: prominence / natural window / action deadlines are
    derived at read time and never delete news or mutate a fact, contract,
    trade or company state.  This handler exists so a room that explicitly
    enqueues a ``NEWS_LIFECYCLE`` checkpoint (e.g. to record what was still
    active at a due time) gets a bounded deterministic result with no side
    effect.  Payload keys (all optional): ``variant_id`` (or task column),
    ``observer``/``target_player_id`` (omitted, ``public``/``*`` or a system
    identity => public-only mode), ``reaction_delay_seconds``,
    ``action_deadline``, ``business_deadline``, ``business_state``,
    ``important``.
    """
    payload = dict(task.get("payload") or {})
    variant_id = str(payload.get("variant_id") or task.get("variant_id") or "").strip()
    if not variant_id:
        return {"status": "DONE", "read_only": True, "reason": "NO_VARIANT_ID"}
    observer_raw = (
        payload.get("observer")
        or payload.get("observer_id")
        or payload.get("target_player_id")
        or task.get("target_id")
    )
    observer: str | None = str(observer_raw) if observer_raw not in (None, "") else None
    if observer in {"public", "*"} or (
        observer is not None and observer.startswith(("host:", "system:"))
    ):
        observer = None
    try:
        reaction_delay = max(0, int(payload.get("reaction_delay_seconds") or 0))
    except (TypeError, ValueError):
        reaction_delay = 0
    result = evaluate_variant_lifecycle(
        variant_id,
        now=now,
        observer=observer,
        reaction_delay_seconds=reaction_delay,
        action_deadline=payload.get("action_deadline") or payload.get("deadline_at"),
        business_deadline=payload.get("business_deadline"),
        business_state=payload.get("business_state"),
        important=payload.get("important"),
    )
    if result is None:
        # Unreadable/unpublished stays indistinguishable from "not found".
        return {
            "status": "DONE",
            "read_only": True,
            "reason": "NOT_VISIBLE_OR_NOT_FOUND",
            "variant_id": variant_id,
            "observer": observer,
        }
    return {
        "status": "DONE",
        "read_only": True,
        "variant_id": variant_id,
        "observer": observer,
        "raw_date": result["raw_date"],
        "archived": result["archived"],
        "is_old": result["is_old"],
        "old_news": result["old_news"],
        "flash_active": result["flash"]["active"],
        "natural_active": result["natural"]["active"],
        "read_protection_active": result["read_protection"]["active"],
        "action": result["action"],
        "business": result["business"],
        "missed_reasons": result["missed_reasons"],
    }


TIME_TASK_HANDLERS = {"NEWS_LIFECYCLE": handle_lifecycle_task}
