"""Room-clock driven scheduling for news-time work (M1 baseline).

Public service boundary for "收件 + 入队，到期再判断" (设计/25 §3/§7,
设计/27 §2/§3.1).  This module owns the persistent queue API, the handler
registry, due-task processing with bounded batches/retry/expiry/pause, and the
best-effort delivery/broadcast/tick hooks.  Timing configuration and delay
sampling live in :mod:`ifrontier.services.news_time_config`; reactor adapters,
fallback specs and the default reaction handlers live in
:mod:`ifrontier.services.news_time_scheduling` and are re-exported lazily here.

Handler contract
----------------
Handlers are synchronous callables ``handler(task: dict, now: datetime)``.
``task`` is the database row decoded with ``payload``/``result`` dicts.  Return
``None`` or a plain dict to complete the task; return
``{"status": "DEFERRED", "due_at": iso}`` to reschedule (attempts are not
consumed); ``{"status": "MISSED"|"EXPIRED", ...}`` records a miss; any
``events`` list (JSON-able dicts or ``EventEnvelopeJson``) is collected for
broadcast.  Raising an exception retries the task until ``max_attempts`` or its
``expires_at`` is reached.  A paused room clock freezes the queue entirely.
"""
from __future__ import annotations

import asyncio
import hashlib  # noqa: F401 - re-exported for callers seeding deterministic draws
import inspect
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from ifrontier.core.logger import get_logger
from ifrontier.infra.sqlite import news_time as time_db
from ifrontier.infra.sqlite.news_time import iso_utc, parse_utc
from ifrontier.services.game_time import economic_now
from ifrontier.services.news_time_config import (
    KIND_ECONOMY_RELEASE,
    KIND_INSPECTION_COMPLETE,
    KIND_LIFECYCLE,
    KIND_PROMOTION_BATCH,
    KIND_PROPAGATION_DELIVER,
    KIND_PROPAGATION_FORWARD,
    KIND_REACTION_BOT_BROADCAST,
    KIND_REACTION_BOT_DELIVERY,
    KIND_REACTION_MM,
    REACTION_KINDS,
    NewsTimingConfig,
    flash_window_seconds,
    is_timed_mode,
    load_timing_config,
    natural_window_seconds,
    promotion_batch_count,
    reaction_expiry_seconds,
    read_protection_seconds,
    room_clock_paused,
    sample_delay,
    stable_fraction,
    timing_mode,
)

_log = get_logger(__name__)

Handler = Callable[[Mapping[str, Any], datetime], Any]


# ---------------------------------------------------------------------------
# Time helpers / task decoding
# ---------------------------------------------------------------------------

def _resolve_now(now: Any = None) -> datetime:
    if now is None:
        return economic_now()
    return parse_utc(now, name="now")


def _decode_task(row: Mapping[str, Any]) -> dict[str, Any]:
    task = dict(row)
    for raw_key, key in (("payload_json", "payload"), ("result_json", "result")):
        raw = task.get(raw_key)
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except (TypeError, ValueError):
                parsed = {}
        elif isinstance(raw, Mapping):
            parsed = dict(raw)
        else:
            parsed = {}
        task[key] = parsed if isinstance(parsed, dict) else {"value": parsed}
    return task


def _auto_expires_at(now_dt: datetime, cfg: NewsTimingConfig | None = None) -> str | None:
    """Optional reaction-task deadline; ``0``/unset means no automatic expiry.

    Closed-market waiting must not expire queued reactions (设计/26 §2: 开盘重新
    评估); only explicit action/guidance/business deadlines use ``expires_at``.
    """
    cfg = cfg or load_timing_config()
    if cfg.reaction_expiry_seconds > 0:
        return iso_utc(now_dt + timedelta(seconds=cfg.reaction_expiry_seconds))
    return None


_ENQUEUE_FIELDS = (
    "kind",
    "dedupe_key",
    "payload",
    "due_at",
    "delay_seconds",
    "seed",
    "slow",
    "batch_index",
    "expires_at",
    "variant_id",
    "card_id",
    "source_group",
    "actor_id",
    "target_id",
    "cohort_id",
    "correlation_id",
    "max_attempts",
)


def enqueue_task(
    *,
    kind: str,
    dedupe_key: str,
    payload: Mapping[str, Any] | None = None,
    due_at: Any = None,
    delay_seconds: int | None = None,
    seed: Any = None,
    slow: bool = False,
    batch_index: int | None = None,
    expires_at: Any = None,
    variant_id: str | None = None,
    card_id: str | None = None,
    source_group: str | None = None,
    actor_id: str | None = None,
    target_id: str | None = None,
    cohort_id: str | None = None,
    correlation_id: str | None = None,
    max_attempts: int | None = None,
    now: Any = None,
) -> tuple[dict[str, Any], bool]:
    """Enqueue one due task idempotently; returns ``(task, created)``.

    ``due_at`` may be given explicitly (room-clock ISO/datetime), or derived
    from ``delay_seconds`` / a deterministic ``sample_delay(kind, seed, ...)``
    relative to ``now`` (default: current room clock).  An existing
    ``dedupe_key`` returns the stored task with ``created=False`` and is never
    resurrected or re-dated.  Safe inside an outer ``transaction()``.
    """
    now_dt = _resolve_now(now)
    cfg = load_timing_config()
    if due_at is not None:
        due_dt = parse_utc(due_at, name="due_at")
    elif delay_seconds is not None:
        due_dt = now_dt + timedelta(seconds=max(0, int(delay_seconds)))
    elif seed is not None:
        due_dt = now_dt + timedelta(
            seconds=sample_delay(kind, seed, slow=bool(slow), batch_index=batch_index)
        )
    else:
        due_dt = now_dt
    expires_dt: datetime | None = None
    if expires_at is not None and expires_at != "":
        expires_dt = parse_utc(expires_at, name="expires_at")
    elif kind in REACTION_KINDS:
        auto = _auto_expires_at(now_dt, cfg)
        if auto is not None:
            expires_dt = parse_utc(auto)
    row, created = time_db.enqueue_task(
        kind=str(kind),
        dedupe_key=str(dedupe_key),
        due_at=iso_utc(due_dt),
        now=now_dt,
        expires_at=iso_utc(expires_dt) if expires_dt is not None else None,
        variant_id=variant_id,
        card_id=card_id,
        source_group=source_group,
        actor_id=actor_id,
        target_id=target_id,
        cohort_id=cohort_id,
        correlation_id=str(correlation_id) if correlation_id is not None else None,
        payload=payload or {},
        max_attempts=int(max_attempts or cfg.task_max_attempts),
    )
    return _decode_task(row), bool(created)


def enqueue_specs(
    specs: Iterable[Mapping[str, Any]], *, now: Any = None
) -> dict[str, Any]:
    """Enqueue scheduler specs using :func:`enqueue_task` keyword names.

    A spec that already is a stored task row (carries ``task_id``/``status``) is
    passed through untouched so hooks may either return specs or enqueue
    themselves.  Per-spec errors are collected instead of aborting the batch.
    """
    now_dt = _resolve_now(now)
    tasks: list[dict[str, Any]] = []
    created: list[dict[str, Any]] = []
    existing: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for spec in specs or []:
        if not isinstance(spec, Mapping):
            errors.append({"error": "spec is not a mapping"})
            continue
        if spec.get("task_id") and spec.get("kind") and spec.get("status"):
            tasks.append(_decode_task(spec))
            continue
        kwargs = {key: spec[key] for key in _ENQUEUE_FIELDS if key in spec}
        if "payload" not in kwargs and isinstance(spec.get("payload_json"), str):
            try:
                kwargs["payload"] = json.loads(spec["payload_json"])
            except (TypeError, ValueError):
                kwargs["payload"] = {}
        try:
            task, is_new = enqueue_task(now=now_dt, **kwargs)
        except Exception as exc:  # noqa: BLE001 - per-spec isolation
            errors.append(
                {"dedupe_key": spec.get("dedupe_key"), "error": f"{type(exc).__name__}: {exc}"}
            )
            continue
        tasks.append(task)
        (created if is_new else existing).append(task)
    return {
        "tasks": tasks,
        "created": created,
        "existing": existing,
        "errors": errors,
        "now": iso_utc(now_dt),
    }


def get_task(task_id: str) -> dict[str, Any] | None:
    row = time_db.get_task(str(task_id))
    return _decode_task(row) if row is not None else None


def get_task_by_dedupe(dedupe_key: str) -> dict[str, Any] | None:
    row = time_db.get_task_by_dedupe(str(dedupe_key))
    return _decode_task(row) if row is not None else None


def list_tasks(
    *,
    status: str | Iterable[str] | None = None,
    kind: str | Iterable[str] | None = None,
    variant_id: str | None = None,
    source_group: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict[str, Any]]:
    rows = time_db.list_tasks(
        status=status,
        kind=kind,
        variant_id=variant_id,
        source_group=source_group,
        limit=limit,
        offset=offset,
    )
    return [_decode_task(row) for row in rows]


def count_pending(kinds: Iterable[str] | None = None) -> int:
    return time_db.count_pending(kinds)


def pending_due_count(now: Any = None, *, respect_pause: bool = True) -> int:
    """Number of tasks due at ``now`` (includes stale claims); 0 while paused."""
    if respect_pause and room_clock_paused():
        return 0
    now_dt = _resolve_now(now)
    cfg = load_timing_config()
    stale = now_dt - timedelta(seconds=cfg.task_lease_seconds)
    return time_db.count_due(now_dt, stale_before=stale)


def backlog_stats(now: Any = None) -> dict[str, Any]:
    return time_db.backlog_stats(_resolve_now(now))


# ---------------------------------------------------------------------------
# Handler registry
# ---------------------------------------------------------------------------

_HANDLERS: dict[str, Handler] = {}


def register_handler(kind: str, handler: Handler | None) -> None:
    """Register (or clear with ``None``) the handler for a task kind."""
    key = str(kind or "").strip()
    if not key:
        raise ValueError("kind is required")
    if handler is None:
        _HANDLERS.pop(key, None)
        return
    if not callable(handler):
        raise TypeError("handler must be callable")
    _HANDLERS[key] = handler


def registered_handlers() -> dict[str, Handler]:
    return dict(_HANDLERS)


def clear_handlers() -> None:
    _HANDLERS.clear()


# ---------------------------------------------------------------------------
# Event helpers (shared with news_time_scheduling)
# ---------------------------------------------------------------------------

def _event_to_dict(event: Any) -> dict[str, Any]:
    if isinstance(event, Mapping):
        return dict(event)
    dump = getattr(event, "model_dump", None)
    if callable(dump):
        return dump(mode="json")
    raise TypeError(f"unsupported event object {type(event)!r}")


def _event_payload(event: Any) -> dict[str, Any]:
    if isinstance(event, Mapping):
        return dict(event.get("payload") or {})
    payload = getattr(event, "payload", None)
    return dict(payload) if isinstance(payload, Mapping) else {}


def _event_type(event: Any) -> str:
    if isinstance(event, Mapping):
        return str(event.get("event_type") or "")
    return str(getattr(event, "event_type", "") or "")


def _event_id(event: Any) -> str:
    if isinstance(event, Mapping):
        return str(event.get("event_id") or "")
    return str(getattr(event, "event_id", "") or "")


def _event_correlation(event: Any) -> str | None:
    if isinstance(event, Mapping):
        raw = event.get("correlation_id")
    else:
        raw = getattr(event, "correlation_id", None)
    return str(raw) if raw else None


def _is_broadcast_event(event: Any) -> bool:
    etype = _event_type(event).upper()
    return "BROADCAST" in etype and "DELIVER" not in etype


def _event_from_dict(data: Mapping[str, Any]) -> Any:
    from ifrontier.domain.events.envelope import EventEnvelopeJson

    return EventEnvelopeJson.model_validate(dict(data))


# ---------------------------------------------------------------------------
# Delivery / broadcast / tick hooks (e.g. viral-flow first-receipt tracking)
# ---------------------------------------------------------------------------

_DELIVERY_HOOKS: list[Callable[..., Any]] = []
_BROADCAST_HOOKS: list[Callable[..., Any]] = []
_TICK_HOOKS: list[Callable[..., Any]] = []


def register_delivery_hook(hook: Callable[..., Any] | None) -> None:
    """Register a best-effort hook called after a *new* targeted delivery."""
    if hook is not None and hook not in _DELIVERY_HOOKS:
        _DELIVERY_HOOKS.append(hook)


def register_broadcast_hook(hook: Callable[..., Any] | None) -> None:
    """Register a best-effort hook called after a *new* broadcast."""
    if hook is not None and hook not in _BROADCAST_HOOKS:
        _BROADCAST_HOOKS.append(hook)


def register_tick_hook(hook: Callable[..., Any] | None) -> None:
    """Register a best-effort hook run once per tick before due processing."""
    if hook is not None and hook not in _TICK_HOOKS:
        _TICK_HOOKS.append(hook)


def clear_hooks() -> None:
    _DELIVERY_HOOKS.clear()
    _BROADCAST_HOOKS.clear()
    _TICK_HOOKS.clear()


def _resolve_awaitable(value: Any) -> Any:
    if not inspect.isawaitable(value):
        return value
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(value)
    close = getattr(value, "close", None)
    if callable(close):
        close()
    raise RuntimeError(
        "news_time: async handler invoked inside a running event loop; "
        "dispatch process_due_tasks through a worker thread"
    )


def _notify_hooks(hooks: Sequence[Callable[..., Any]], **kwargs: Any) -> None:
    for hook in list(hooks):
        try:
            _resolve_awaitable(hook(**kwargs))
        except Exception:  # noqa: BLE001 - hooks must never break delivery
            _log.exception("news_time: %s hook failed", getattr(hook, "__name__", hook))


def _ensure_optional_registrations() -> None:
    """Let milestone modules attach their handlers/hooks lazily (M2-A)."""
    try:
        from ifrontier.services import news_propagation

        ensure = getattr(news_propagation, "ensure_time_registration", None)
        if callable(ensure):
            ensure()
    except Exception:  # noqa: BLE001 - optional until that milestone lands
        pass


def notify_delivery_hooks(**kwargs: Any) -> None:
    if not is_timed_mode():
        return
    _ensure_optional_registrations()
    _notify_hooks(_DELIVERY_HOOKS, **kwargs)


def notify_broadcast_hooks(**kwargs: Any) -> None:
    if not is_timed_mode():
        return
    _ensure_optional_registrations()
    _notify_hooks(_BROADCAST_HOOKS, **kwargs)


def run_tick_hooks(now: Any = None) -> None:
    if not is_timed_mode():
        return
    _ensure_optional_registrations()
    _notify_hooks(_TICK_HOOKS, now=_resolve_now(now))


# ---------------------------------------------------------------------------
# Due-task processing
# ---------------------------------------------------------------------------

def _phase(kind: str) -> int:
    """0 = send/deliver/decide/observe phase; 1 = bot/MM reaction phase."""
    return 1 if "REACTION" in str(kind).upper() else 0


def _output_to_result(out: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Normalise a handler return value into ``(result_dict, event_dicts)``."""
    if out is None:
        return {}, []
    if isinstance(out, Mapping):
        data = dict(out)
    elif isinstance(out, (list, tuple)):
        data = {"events": list(out)}
    else:
        return {"value": out}, []
    events_raw: list[Any] = []
    if "events" in data and data["events"] is not None:
        raw = data.pop("events")
        if isinstance(raw, (list, tuple)):
            events_raw.extend(raw)
        else:
            events_raw.append(raw)
    if "event" in data and data["event"] is not None:
        events_raw.append(data.pop("event"))
    events = [_event_to_dict(ev) for ev in events_raw if ev is not None]
    return data, events


def _fail_claimed_task(
    task: Mapping[str, Any],
    *,
    now_dt: datetime,
    error: str,
    cfg: NewsTimingConfig,
) -> tuple[str, str | None]:
    """Apply retry/deadline policy to a claimed task; returns ``(outcome, retry_at)``."""
    task_id = str(task["task_id"])
    attempts = int(task.get("attempts") or 0)
    max_attempts = max(1, int(task.get("max_attempts") or cfg.task_max_attempts))
    expires_at = task.get("expires_at")
    now_iso = iso_utc(now_dt)
    if expires_at and str(expires_at) <= now_iso:
        time_db.expire_task(
            task_id,
            now=now_dt,
            reason="EXPIRED_ON_FAILURE",
            result={"status": "EXPIRED", "error": error, "attempts": attempts},
        )
        return "EXPIRED", None
    if attempts < max_attempts:
        retry_dt = now_dt + timedelta(seconds=cfg.task_retry_delay_seconds)
        if expires_at and str(expires_at) <= iso_utc(retry_dt):
            time_db.expire_task(
                task_id,
                now=now_dt,
                reason="NO_TIME_FOR_RETRY",
                result={
                    "status": "EXPIRED",
                    "error": error,
                    "attempts": attempts,
                    "expires_at": expires_at,
                },
            )
            return "EXPIRED", None
        time_db.fail_task(task_id, now=now_dt, error=error, retry_at=retry_dt)
        return "RETRY", iso_utc(retry_dt)
    time_db.fail_task(task_id, now=now_dt, error=error)
    return "FAILED", None


def process_due_tasks(
    now: Any = None,
    handlers: Mapping[str, Handler] | None = None,
    limit: int | None = None,
    *,
    respect_pause: bool = True,
) -> dict[str, Any]:
    """Execute due tasks in room-clock order, with bounded batches and isolation.

    Ordering: non-reaction work (send/deliver/promotion/forward/inspection) is
    processed before reaction work so same-tick deliveries can join a reaction
    judgment; within each phase rows run by ``(due_at, rowid)``.  A share of the
    batch is reserved for reactions when both phases are backlogged so a stream
    of deliveries cannot starve due decisions.

    A paused room clock freezes the queue: no expiry sweep, claim, deferral or
    execution happens until the clock resumes.  ``respect_pause=False`` is only
    for low-level tests that deliberately drive a paused room.
    """
    now_dt = _resolve_now(now)
    now_iso = iso_utc(now_dt)
    cfg = load_timing_config()
    batch_limit = max(1, int(limit if limit is not None else cfg.task_batch_limit))
    handler_map: dict[str, Handler] = dict(_HANDLERS)
    if handlers:
        handler_map.update(handlers)
    stale_before = now_dt - timedelta(seconds=cfg.task_lease_seconds)

    outcome: dict[str, Any] = {
        "now": now_iso,
        "limit": batch_limit,
        "paused": False,
        "claimed": 0,
        "completed": 0,
        "failed": 0,
        "deferred": 0,
        "expired": 0,
        "unhandled": 0,
        "processed": [],
        "errors": [],
        "events": [],
    }

    if respect_pause and room_clock_paused():
        outcome["paused"] = True
        outcome["backlog"] = time_db.backlog_stats(now_dt)
        return outcome

    # 1) Deadlines are inclusive: anything whose expires_at <= now is missed
    #    without running its handler.
    expired_rows = time_db.expire_overdue_tasks(now_dt)
    outcome["expired"] += len(expired_rows)
    for row in expired_rows:
        outcome["processed"].append(
            {
                "task_id": row.get("task_id"),
                "kind": row.get("kind"),
                "due_at": row.get("due_at"),
                "expires_at": row.get("expires_at"),
                "attempts": row.get("attempts"),
                "outcome": "EXPIRED",
            }
        )

    # 2) Fetch due work; fetch more than the batch so priority ordering is not
    #    decided by the SQL LIMIT alone.
    fetch_limit = min(max(batch_limit * 4, batch_limit), 1024)
    due = [
        _decode_task(row)
        for row in time_db.list_due_tasks(
            now_dt, limit=fetch_limit, stale_before=stale_before
        )
    ]

    # 3) Phase ordering with a reserved reaction share (anti-starvation).
    phase0 = [t for t in due if _phase(t["kind"]) == 0]
    phase1 = [t for t in due if _phase(t["kind"]) == 1]
    if len(phase0) + len(phase1) <= batch_limit:
        ordered = phase0 + phase1
    else:
        min_react = min(len(phase1), max(1, batch_limit // 3)) if phase1 else 0
        take0 = phase0[: max(0, batch_limit - min_react)]
        take1 = phase1[: min(len(phase1), batch_limit - len(take0))]
        ordered = take0 + take1

    for candidate in ordered:
        task_id = str(candidate["task_id"])
        claimed = time_db.claim_task(task_id, now=now_dt, stale_before=stale_before)
        if claimed is None:
            continue
        task = _decode_task(claimed)
        kind = str(task["kind"])
        outcome["claimed"] += 1
        try:
            wait_seconds = max(
                0.0, (now_dt - parse_utc(task["due_at"], name="due_at")).total_seconds()
            )
        except ValueError:
            wait_seconds = 0.0
        entry: dict[str, Any] = {
            "task_id": task_id,
            "kind": kind,
            "due_at": task.get("due_at"),
            "expires_at": task.get("expires_at"),
            "attempts": int(task.get("attempts") or 0),
            "wait_seconds": round(wait_seconds, 3),
        }

        # Re-check the deadline after claiming (a task could expire between the
        # sweep and the claim, especially under contention).
        expires_at = task.get("expires_at")
        if expires_at and str(expires_at) <= now_iso:
            time_db.expire_task(
                task_id,
                now=now_dt,
                reason="EXPIRED_AT_CLAIM",
                result={"status": "EXPIRED", "missed": True, "reason": "EXPIRED"},
            )
            outcome["expired"] += 1
            entry["outcome"] = "EXPIRED"
            outcome["processed"].append(entry)
            continue

        handler = handler_map.get(kind)
        if handler is None:
            retry_dt = now_dt + timedelta(seconds=cfg.task_retry_delay_seconds)
            time_db.reschedule_task(
                task_id,
                due_at=retry_dt,
                now=now_dt,
                result={"status": "WAITING", "reason": "NO_HANDLER", "kind": kind},
            )
            outcome["unhandled"] += 1
            entry["outcome"] = "UNHANDLED"
            entry["retry_at"] = iso_utc(retry_dt)
            outcome["processed"].append(entry)
            if len(outcome["errors"]) < 20:
                outcome["errors"].append(
                    {"task_id": task_id, "kind": kind, "error": "NO_HANDLER"}
                )
            continue

        try:
            raw = handler(task, now_dt)
            raw = _resolve_awaitable(raw)
            data, events = _output_to_result(raw)
        except Exception as exc:  # noqa: BLE001 - one failing task must not abort the tick
            error_text = f"{type(exc).__name__}: {exc}"
            _log.exception("news_time: task %s (%s) failed", task_id, kind)
            fail_outcome, retry_at = _fail_claimed_task(
                task, now_dt=now_dt, error=error_text, cfg=cfg
            )
            entry["outcome"] = fail_outcome
            entry["error"] = error_text
            if retry_at:
                entry["retry_at"] = retry_at
            if fail_outcome == "EXPIRED":
                outcome["expired"] += 1
            elif fail_outcome == "FAILED":
                outcome["failed"] += 1
            if len(outcome["errors"]) < 20:
                outcome["errors"].append(
                    {"task_id": task_id, "kind": kind, "error": error_text}
                )
            outcome["processed"].append(entry)
            continue

        status = str(data.get("status") or "").strip().upper()
        entry["event_count"] = len(events)
        if status in {"DEFERRED", "DEFER"}:
            raw_due = data.get("due_at") or data.get("reschedule_at") or data.get("retry_at")
            if raw_due:
                try:
                    new_due = parse_utc(raw_due, name="due_at")
                except ValueError:
                    new_due = now_dt + timedelta(seconds=cfg.task_retry_delay_seconds)
            else:
                new_due = now_dt + timedelta(seconds=cfg.task_retry_delay_seconds)
            if new_due <= now_dt:
                new_due = now_dt + timedelta(seconds=1)
            time_db.reschedule_task(
                task_id,
                due_at=new_due,
                now=now_dt,
                result=data,
                decrement_attempts=True,
            )
            outcome["deferred"] += 1
            entry["outcome"] = "DEFERRED"
            entry["deferred_until"] = iso_utc(new_due)
            entry["reason"] = data.get("reason")
        elif status == "EXPIRED":
            time_db.expire_task(
                task_id,
                now=now_dt,
                reason=str(data.get("reason") or "EXPIRED_BY_HANDLER"),
                result=data,
            )
            outcome["expired"] += 1
            entry["outcome"] = "EXPIRED"
            entry["reason"] = data.get("reason")
        elif status == "FAILED":
            error_text = str(data.get("error") or data.get("reason") or "HANDLER_FAILED")
            fail_outcome, retry_at = _fail_claimed_task(
                task, now_dt=now_dt, error=error_text, cfg=cfg
            )
            entry["outcome"] = fail_outcome
            entry["error"] = error_text
            if retry_at:
                entry["retry_at"] = retry_at
            if fail_outcome == "EXPIRED":
                outcome["expired"] += 1
            elif fail_outcome == "FAILED":
                outcome["failed"] += 1
            if len(outcome["errors"]) < 20:
                outcome["errors"].append(
                    {"task_id": task_id, "kind": kind, "error": error_text}
                )
        else:
            time_db.complete_task(task_id, now=now_dt, result=data, status="DONE")
            outcome["completed"] += 1
            entry["outcome"] = status if status in {"MISSED", "DONE"} else "DONE"
            if data.get("outcome") is not None:
                entry["handler_outcome"] = data.get("outcome")
            if data.get("reason") is not None:
                entry["reason"] = data.get("reason")
        if events:
            outcome["events"].extend(events)
        outcome["processed"].append(entry)

    outcome["backlog"] = time_db.backlog_stats(now_dt)
    return outcome


# ---------------------------------------------------------------------------
# Lazy re-exports from news_time_scheduling (keeps import graph acyclic)
# ---------------------------------------------------------------------------

def default_handlers(runner: Any) -> dict[str, Handler]:
    """Handlers for bot/MM reaction kinds; prefers ``process_scheduled_reaction``."""
    from ifrontier.services.news_time_scheduling import default_handlers as _impl

    return _impl(runner)


def enqueue_reactor(
    target: Any, *, now: Any = None, force: bool | None = None
) -> Callable[..., list[Any]] | None:
    """Adapt a reactor/runner into a timed enqueueing reactor (see scheduling)."""
    from ifrontier.services.news_time_scheduling import enqueue_reactor as _impl

    return _impl(target, now=now, force=force)


def schedule_broadcast_reactions(
    runner: Any,
    *,
    broadcast_event: Any,
    now: Any = None,
    force: bool | None = None,
) -> list[dict[str, Any]]:
    """Enqueue delayed per-cohort broadcast reactions; returns stored tasks."""
    from ifrontier.services.news_time_scheduling import (
        schedule_broadcast_reactions as _impl,
    )

    return _impl(runner, broadcast_event=broadcast_event, now=now, force=force)


def schedule_delivery_reaction(
    runner: Any,
    *,
    delivery_event: Any,
    now: Any = None,
) -> dict[str, Any] | None:
    """Enqueue the delayed reaction for one bot-targeted delivery."""
    from ifrontier.services.news_time_scheduling import (
        schedule_delivery_reaction as _impl,
    )

    return _impl(runner, delivery_event=delivery_event, now=now)


def next_market_open(now_dt: datetime) -> datetime:
    from ifrontier.services.news_time_scheduling import next_market_open as _impl

    return _impl(now_dt)


reaction_scheduler = enqueue_reactor


__all__ = [
    "Handler",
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
    "backlog_stats",
    "clear_handlers",
    "clear_hooks",
    "count_pending",
    "default_handlers",
    "enqueue_reactor",
    "enqueue_specs",
    "enqueue_task",
    "flash_window_seconds",
    "get_task",
    "get_task_by_dedupe",
    "is_timed_mode",
    "iso_utc",
    "list_tasks",
    "load_timing_config",
    "natural_window_seconds",
    "next_market_open",
    "notify_broadcast_hooks",
    "notify_delivery_hooks",
    "parse_utc",
    "pending_due_count",
    "process_due_tasks",
    "promotion_batch_count",
    "reaction_expiry_seconds",
    "reaction_scheduler",
    "read_protection_seconds",
    "register_broadcast_hook",
    "register_delivery_hook",
    "register_handler",
    "register_tick_hook",
    "registered_handlers",
    "run_tick_hooks",
    "sample_delay",
    "schedule_broadcast_reactions",
    "schedule_delivery_reaction",
    "stable_fraction",
    "timing_mode",
]
