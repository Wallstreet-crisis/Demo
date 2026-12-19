"""Delayed patch-inspection completion (design 28 / M3).

``POST /news/patches/commit`` accepts an inspection, charges/reserves the fee
and enqueues a durable ``NEWS_INSPECTION_COMPLETE`` task.  The hidden layer is
read from the news chain only when that task runs 6-12s later on the room
clock; before then the result query and the accept response expose no window
text/differences.  Completion is idempotent and never charges again.

Time-core owns the timer; coverage/progress are written only on completion so
a pending/aborted inspection never grants free peek coverage.  If the reader
has lost access or the chain changed before completion the task fails
closed and reveals nothing (billing/refund of that rare case is recorded as a
remaining risk in the acceptance record).
"""
from __future__ import annotations

import hashlib
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Mapping, Optional

from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.infra.sqlite import news_mutation as mut_db
from ifrontier.services.game_time import economic_now, parse_time_utc

_LOG = logging.getLogger(__name__)

KIND_INSPECTION_COMPLETE = "NEWS_INSPECTION_COMPLETE"
ENV_DELAY_MIN = "IF_NEWS_INSPECTION_DELAY_MIN"
ENV_DELAY_MAX = "IF_NEWS_INSPECTION_DELAY_MAX"
DEFAULT_DELAY_MIN = 6
DEFAULT_DELAY_MAX = 12


def _env_int(name: str, default: int, *, minimum: int = 1, maximum: int = 120) -> int:
    import os

    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return int(default)
    try:
        value = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return int(default)
    return max(minimum, min(maximum, value))


def inspection_delay_bounds() -> tuple[int, int]:
    low = _env_int(ENV_DELAY_MIN, DEFAULT_DELAY_MIN, minimum=1)
    high = _env_int(ENV_DELAY_MAX, DEFAULT_DELAY_MAX, minimum=low)
    return low, high


def sample_inspection_delay(seed: str) -> int:
    low, high = inspection_delay_bounds()
    if high <= low:
        return low
    digest = hashlib.sha256(f"inspection-delay|{seed}".encode("utf-8")).digest()
    unit = int.from_bytes(digest[:8], "big") / float(2**64 - 1)
    return low + int(unit * (high - low + 1)) % (high - low + 1)


def _parse_now(now: Any) -> datetime:
    if now is None:
        return economic_now()
    if isinstance(now, datetime):
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    return parse_time_utc(now, name="now")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def handle_inspection_complete(task: Mapping[str, Any], now: Any = None) -> Dict[str, Any]:
    """Time-core handler for ``NEWS_INSPECTION_COMPLETE``."""
    now_dt = _parse_now(now)
    payload = dict(task.get("payload") or {}) if isinstance(task, Mapping) else {}
    inspection_id = str(payload.get("inspection_id") or "")
    base = {"inspection_id": inspection_id, "completed_at": _iso(now_dt)}
    row = mut_db.get_inspection_by_id(inspection_id) if inspection_id else None
    if row is None:
        return {**base, "status": "DONE", "outcome": "MISSING"}
    current_status = str(row.get("status") or "READY").upper()
    if current_status == "READY":
        return {**base, "status": "DONE", "outcome": "ALREADY_READY", "ready": True}
    if current_status == "FAILED":
        return {**base, "status": "DONE", "outcome": "ALREADY_FAILED", "ready": False}
    ready_raw = str(row.get("ready_at") or payload.get("ready_at") or "")
    if ready_raw:
        try:
            ready_dt = _parse_now(ready_raw)
        except Exception:  # noqa: BLE001
            ready_dt = now_dt
        if now_dt < ready_dt:
            return {
                **base,
                "status": "DEFERRED",
                "due_at": _iso(ready_dt),
                "reason": "NOT_YET_READY",
            }
    try:
        from ifrontier.services.news_mutation import NewsMutationError, NewsMutationService
        from ifrontier.services.news_mutation_core import _actor, _chain_rows
        from ifrontier.services import news_patch
        from ifrontier.services.news_mutation_pricing import INSPECTION_OP, _max_window_units

        variant_id = str(row.get("variant_id") or "")
        actor = _actor(str(row.get("account_id") or ""))
        layer = int(row.get("layer") or 0)
        start = int(row.get("window_start") or 0)
        length = int(row.get("window_length") or 0)
        service = NewsMutationService()
        ctx = service._prepare_inspection(
            actor=actor,
            variant_id=variant_id,
            layer=layer,
            window_start=start,
            window_length=length,
        )
        if str(ctx["row"].get("variant_id") or "") != variant_id:
            raise ValueError("target changed")
        if int(ctx["depth"]) < layer:
            raise ValueError("chain changed")
        chain_texts = [str(item.get("text") or "") for item in ctx["chain"]]
        free = bool(ctx["free"])
        result = news_patch.inspect_layer(
            chain_texts,
            layer,
            start,
            length,
            max_window_units=_max_window_units(),
            cap_hidden=not free,
        )
        if int(result["window"]["length"]) != length:
            raise ValueError("window changed")
        result_json = __import__("json").dumps(result, ensure_ascii=False)
        mut_db.mark_inspection_ready(
            inspection_id,
            result_digest=str(result.get("digest") or ""),
            result_json=result_json,
            ready_at=_iso(now_dt),
        )
        # Coverage/progress are recorded only now, after the real reveal.
        intervals = payload.get("new_intervals") or []
        units_after = int(payload.get("units_after") or row.get("units_charged") or 0)
        source_id = str(row.get("source_id") or "")
        if intervals and source_id:
            try:
                mut_db.add_coverage(
                    str(row.get("account_id") or ""),
                    source_id,
                    variant_id,
                    layer,
                    [(int(a), int(b)) for a, b in intervals],
                )
                mut_db.set_progress(
                    str(row.get("account_id") or ""),
                    source_id,
                    INSPECTION_OP,
                    units_after,
                )
            except Exception:  # noqa: BLE001 - reveal already persisted; coverage retry risk noted
                _LOG.exception("news_inspection: coverage update failed for %s", inspection_id)
        return {
            **base,
            "status": "DONE",
            "outcome": "READY",
            "ready": True,
            "window_length": int(result.get("window", {}).get("length") or length),
            "changed": bool(result.get("changed")),
        }
    except Exception as exc:  # noqa: BLE001 - fail closed, never reveal partial content
        _LOG.info("news_inspection: inspection %s failed closed: %s", inspection_id, type(exc).__name__)
        try:
            mut_db.mark_inspection_failed(
                inspection_id,
                reason=type(exc).__name__,
                at=_iso(now_dt),
            )
        except Exception:  # noqa: BLE001
            pass
        return {**base, "status": "DONE", "outcome": "FAILED_CLOSED", "ready": False}


TIME_TASK_HANDLERS = {KIND_INSPECTION_COMPLETE: handle_inspection_complete}


__all__ = [
    "ENV_DELAY_MAX",
    "ENV_DELAY_MIN",
    "KIND_INSPECTION_COMPLETE",
    "TIME_TASK_HANDLERS",
    "handle_inspection_complete",
    "inspection_delay_bounds",
    "sample_inspection_delay",
]
