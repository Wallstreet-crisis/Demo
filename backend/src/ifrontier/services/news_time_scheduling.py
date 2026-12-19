"""Reactor adapters, scheduler hooks and default reaction handlers for news time.

Production call sites (delivery runner, tick/recovery, legacy routes) hand a
bot runner to :func:`enqueue_reactor` / :func:`schedule_broadcast_reactions` /
:func:`schedule_delivery_reaction` so a delivery or broadcast only *records*
work; the due handler later runs ``runner.process_scheduled_reaction(task, now)``
(market-bots owns the decision/order logic).

When ``schedule_broadcast_reactions`` / ``schedule_delivery_reaction`` are not
available on the runner (market-bots not landed yet) this module builds
equivalent per-cohort/per-target specs from ``runner._cohorts`` so the queue and
its tests keep working.  The fallback due handler likewise calls the old
immediate methods (single-cohort proxy for broadcasts) and marks its result
``fallback=True``; formal M1 acceptance requires the real
``process_scheduled_reaction`` and never treats fallback results as evidence.
"""
from __future__ import annotations

import copy
import importlib
import inspect
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any

from ifrontier.core.logger import get_logger
from ifrontier.infra.sqlite.news_time import iso_utc, parse_utc
from ifrontier.services.game_time import is_holiday, load_game_time_config_from_env
from ifrontier.services.news_time import (
    Handler,
    _decode_task,
    _event_correlation,
    _event_from_dict,
    _event_id,
    _event_payload,
    _event_to_dict,
    _event_type,
    _is_broadcast_event,
    _resolve_awaitable,
    _resolve_now,
    enqueue_specs,
    get_task,
)
from ifrontier.services.news_time_config import (
    KIND_REACTION_BOT_BROADCAST,
    KIND_REACTION_BOT_DELIVERY,
    KIND_REACTION_MM,
    REACTION_KINDS,
    load_timing_config,
    sample_delay,
    stable_fraction,
)

_log = get_logger(__name__)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _call_with_supported_kwargs(fn: Callable[..., Any], **kwargs: Any) -> Any:
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(**kwargs)
    params = signature.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(**kwargs)
    filtered = {key: value for key, value in kwargs.items() if key in params}
    return fn(**filtered)


def _auto_expires_at(now_dt: datetime) -> str | None:
    """Optional automatic reaction expiry; disabled (``None``) by default."""
    cfg = load_timing_config()
    if cfg.reaction_expiry_seconds > 0:
        return iso_utc(now_dt + timedelta(seconds=cfg.reaction_expiry_seconds))
    return None


def _event_base_time(event: Any) -> datetime | None:
    """Best room-clock instant for an exposure, independent of wall/economic now.

    Explicit test ticks (``run_tick(now=t)`` / ``advance_deliveries(now=t)``)
    may pass a ``now`` that differs from ``economic_now()``; the persisted
    event time is the authoritative exposure instant, so delayed due times are
    derived from it rather than from "whenever the reactor happens to run".
    """
    candidates: list[datetime] = []
    raw_occurred = (
        event.get("occurred_at") if isinstance(event, Mapping) else getattr(event, "occurred_at", None)
    )
    if raw_occurred:
        try:
            candidates.append(parse_utc(raw_occurred, name="occurred_at"))
        except ValueError:
            pass
    payload = _event_payload(event)
    for key in ("effective_at", "delivered_at", "broadcasted_at"):
        raw = payload.get(key)
        if raw:
            try:
                candidates.append(parse_utc(raw, name=key))
            except ValueError:
                pass
    return max(candidates) if candidates else None


def _extract_runner(target: Any) -> Any | None:
    """Resolve the bot runner from a reactor function, runner or wrapper."""
    if target is None:
        return None
    if getattr(target, "__ifrontier_timed__", False):
        return getattr(target, "__ifrontier_runner__", None)
    runner = getattr(target, "__ifrontier_runner__", None)
    if runner is not None:
        return runner
    if callable(getattr(target, "schedule_broadcast_reactions", None)) or callable(
        getattr(target, "process_scheduled_reaction", None)
    ):
        return target
    if hasattr(target, "_cohorts"):
        return target
    inner = getattr(target, "runner", None)
    if inner is not None and (
        hasattr(inner, "_cohorts")
        or callable(getattr(inner, "process_scheduled_reaction", None))
    ):
        return inner
    return None


def _cohorts_of(runner: Any) -> list[Any]:
    cohorts = getattr(runner, "_cohorts", None)
    return list(cohorts) if cohorts else []


def _cohort_field(cohort: Any, name: str) -> str:
    value = getattr(cohort, name, None)
    if value is None and isinstance(cohort, Mapping):
        value = cohort.get(name)
    return str(value or "")


def _cohort_accounts(runner: Any) -> set[str]:
    return {_cohort_field(c, "account_id") for c in _cohorts_of(runner)} - {""}


def _is_slow_cohort(cohort: Any) -> bool:
    explicit = getattr(cohort, "slow", None)
    if isinstance(explicit, bool):
        return explicit
    persona = _cohort_field(cohort, "persona").lower()
    cohort_id = _cohort_field(cohort, "cohort_id").lower()
    return persona == "institution" or cohort_id.startswith(("inst", "insider"))


# ---------------------------------------------------------------------------
# Fallback specs (used only while market-bots' schedule_* hooks are absent)
# ---------------------------------------------------------------------------

def _spec_common(
    *,
    kind: str,
    dedupe_key: str,
    variant_id: str,
    card_id: str,
    source_group: str,
    cohort_id: str,
    account_id: str,
    correlation_id: str | None,
    payload: dict[str, Any],
    delay_seconds: int,
    expires_at: str | None,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "dedupe_key": dedupe_key,
        "delay_seconds": int(delay_seconds),
        "expires_at": expires_at,
        "variant_id": variant_id or None,
        "card_id": card_id or None,
        "source_group": source_group or None,
        "actor_id": "system",
        "target_id": account_id or None,
        "cohort_id": cohort_id or None,
        "correlation_id": correlation_id,
        "payload": payload,
    }


def _fallback_broadcast_specs(
    runner: Any, broadcast_event: Any, now_dt: datetime, *, force: bool | None = None
) -> list[dict[str, Any]]:
    payload = _event_payload(broadcast_event)
    variant_id = str(payload.get("variant_id") or "")
    card_id = str(payload.get("card_id") or "")
    channel = str(payload.get("channel") or "")
    event_id = _event_id(broadcast_event)
    correlation_id = _event_correlation(broadcast_event)
    source_group = str(payload.get("source_group") or card_id or "")
    forced = bool(force) if force is not None else channel == "GLOBAL_MANDATORY"
    event_dict = _event_to_dict(broadcast_event)
    expires = _auto_expires_at(now_dt)
    specs: list[dict[str, Any]] = []
    for cohort in _cohorts_of(runner):
        cohort_id = _cohort_field(cohort, "cohort_id")
        account_id = _cohort_field(cohort, "account_id")
        if not cohort_id or not account_id:
            continue
        seed = f"broadcast:{variant_id}:{event_id}:{cohort_id}"
        delay = sample_delay(
            KIND_REACTION_BOT_BROADCAST, seed, slow=_is_slow_cohort(cohort)
        )
        attention = True if forced else stable_fraction(f"attention:{seed}") < 0.4
        specs.append(
            _spec_common(
                kind=KIND_REACTION_BOT_BROADCAST,
                # One first-judgment task per exact version + cohort: repeated
                # broadcasts/multi-channel exposures never reset the countdown.
                dedupe_key=f"reaction:bot:broadcast:{variant_id}:{cohort_id}",
                variant_id=variant_id,
                card_id=card_id,
                source_group=source_group,
                cohort_id=cohort_id,
                account_id=account_id,
                correlation_id=correlation_id,
                payload={
                    "trigger_kind": "broadcast",
                    "trigger_event": event_dict,
                    "broadcast_event_id": event_id,
                    "event_type": _event_type(broadcast_event),
                    "channel": channel,
                    "force": forced,
                    "attention": attention,
                    "variant_id": variant_id,
                    "card_id": card_id,
                    "source_group": source_group,
                    "cohort_id": cohort_id,
                    "account_id": account_id,
                    "correlation_id": correlation_id,
                    "schedule_seed": seed,
                },
                delay_seconds=delay,
                expires_at=expires,
            )
        )
    return specs


def _fallback_delivery_spec(
    runner: Any, delivery_event: Any, now_dt: datetime
) -> dict[str, Any] | None:
    payload = _event_payload(delivery_event)
    target = str(payload.get("to_player_id") or "")
    cohort = next(
        (c for c in _cohorts_of(runner) if _cohort_field(c, "account_id") == target),
        None,
    )
    if not target or cohort is None:
        return None
    variant_id = str(payload.get("variant_id") or "")
    card_id = str(payload.get("card_id") or "")
    delivery_id = (
        str(payload.get("delivery_id") or "")
        or _event_correlation(delivery_event)
        or _event_id(delivery_event)
    )
    correlation_id = _event_correlation(delivery_event)
    source_group = str(payload.get("source_group") or card_id or "")
    seed = f"delivery:{variant_id}:{target}:{delivery_id}"
    delay = sample_delay(
        KIND_REACTION_BOT_DELIVERY, seed, slow=_is_slow_cohort(cohort)
    )
    event_dict = _event_to_dict(delivery_event)
    return _spec_common(
        kind=KIND_REACTION_BOT_DELIVERY,
        # First judgment keyed by exact version + recipient account: repeated
        # channels/retries of the same version reuse the task (mentions only).
        dedupe_key=f"reaction:bot:delivery:{variant_id}:{target}",
        variant_id=variant_id,
        card_id=card_id,
        source_group=source_group,
        cohort_id=_cohort_field(cohort, "cohort_id"),
        account_id=target,
        correlation_id=correlation_id,
        payload={
            "trigger_kind": "delivery",
            "trigger_event": event_dict,
            "delivery_id": str(payload.get("delivery_id") or ""),
            "variant_id": variant_id,
            "card_id": card_id,
            "source_group": source_group,
            "to_player_id": target,
            "from_actor_id": str(payload.get("from_actor_id") or ""),
            "delivery_reason": str(payload.get("delivery_reason") or ""),
            "cohort_id": _cohort_field(cohort, "cohort_id"),
            "account_id": target,
            "correlation_id": correlation_id,
            "schedule_seed": seed,
        },
        delay_seconds=delay,
        expires_at=_auto_expires_at(now_dt),
    )


def _materialize_schedule(result: Any, now_dt: datetime) -> list[dict[str, Any]]:
    """Turn a scheduler hook result (specs or stored rows) into enqueued tasks."""
    if result is None:
        return []
    if isinstance(result, Mapping):
        if isinstance(result.get("tasks"), (list, tuple)):
            items = list(result["tasks"])
        else:
            items = [result]
    elif isinstance(result, (list, tuple)):
        items = list(result)
    else:
        items = [result]
    specs: list[Mapping[str, Any]] = []
    tasks: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        if item.get("task_id") and item.get("status") and item.get("kind"):
            tasks.append(_decode_task(item))
        else:
            specs.append(item)
    if specs:
        outcome = enqueue_specs(specs, now=now_dt)
        if outcome["errors"]:
            raise RuntimeError(
                "news_time: failed to enqueue reaction task(s): "
                + str(outcome["errors"][:5])
            )
        tasks.extend(outcome["tasks"])
    return tasks


# ---------------------------------------------------------------------------
# Public scheduling API
# ---------------------------------------------------------------------------

def schedule_broadcast_reactions(
    runner: Any,
    *,
    broadcast_event: Any,
    now: Any = None,
    force: bool | None = None,
) -> list[dict[str, Any]]:
    """Enqueue delayed per-cohort reactions for one broadcast exposure.

    Delegates to ``runner.schedule_broadcast_reactions`` when available;
    otherwise builds equivalent per-cohort specs locally.  Returns stored task
    rows and raises when a task could not be persisted, so ``react_once`` never
    writes a success marker for work that was not actually queued.
    """
    now_dt = _resolve_now(now)
    method = getattr(runner, "schedule_broadcast_reactions", None)
    if callable(method):
        kwargs: dict[str, Any] = {"broadcast_event": broadcast_event, "now": now_dt}
        if force is not None:
            kwargs["force"] = bool(force)
        return _materialize_schedule(
            _resolve_awaitable(_call_with_supported_kwargs(method, **kwargs)), now_dt
        )
    return _materialize_schedule(
        _fallback_broadcast_specs(runner, broadcast_event, now_dt, force=force), now_dt
    )


def schedule_delivery_reaction(
    runner: Any,
    *,
    delivery_event: Any,
    now: Any = None,
) -> dict[str, Any] | None:
    """Enqueue the delayed reaction for one targeted delivery (bot targets only)."""
    now_dt = _resolve_now(now)
    method = getattr(runner, "schedule_delivery_reaction", None)
    if callable(method):
        result = _resolve_awaitable(
            _call_with_supported_kwargs(
                method, delivery_event=delivery_event, now=now_dt
            )
        )
    else:
        result = _fallback_delivery_spec(runner, delivery_event, now_dt)
    tasks = _materialize_schedule(result, now_dt)
    return tasks[0] if tasks else None


def enqueue_reactor(
    target: Any, *, now: Any = None, force: bool | None = None
) -> Callable[..., list[Any]] | None:
    """Adapt a reactor / runner into a timed **enqueueing** reactor.

    The returned callable accepts ``broadcast_event=...`` / ``delivery_event=...``
    (and a single positional event, for ``company_news``), enqueues the delayed
    work and returns ``[]``.  Usable as the ``reactor`` for ``react_once``, the
    legacy delivery routes and the company-disclosure publisher.  If no bot
    runner can be resolved the target is returned unchanged (low-level immediate
    compatibility; production call sites always pass a runner-backed reactor).
    """
    if target is None:
        return None
    if getattr(target, "__ifrontier_timed__", False) and now is None and force is None:
        return target
    runner = _extract_runner(target)
    if runner is None:
        _log.warning(
            "news_time: timed mode could not resolve a bot runner from %r; "
            "keeping the immediate reactor",
            target,
        )
        return target
    fixed_now = _resolve_now(now) if now is not None else None

    def _react(*args: Any, **kwargs: Any) -> list[Any]:
        event = kwargs.get("broadcast_event")
        is_broadcast = event is not None
        if event is None:
            event = kwargs.get("delivery_event")
        if event is None and args:
            event = args[0]
            is_broadcast = _is_broadcast_event(event)
        if event is None:
            raise ValueError("news_time enqueue reactor requires an event")
        if fixed_now is not None:
            current = fixed_now
        else:
            # Prefer the exposure's own room-clock time over economic_now():
            # explicit now ticks must not shift due times.
            current = _event_base_time(event) or _resolve_now(None)
        if is_broadcast:
            schedule_broadcast_reactions(
                runner, broadcast_event=event, now=current, force=force
            )
        else:
            schedule_delivery_reaction(runner, delivery_event=event, now=current)
        return []

    _react.__ifrontier_runner__ = runner  # type: ignore[attr-defined]
    _react.__ifrontier_timed__ = True  # type: ignore[attr-defined]
    return _react


# ---------------------------------------------------------------------------
# Market session helpers (fallback handler + tests)
# ---------------------------------------------------------------------------

def _market_session_at(now_dt: datetime) -> tuple[bool, datetime]:
    """Return ``(is_trading, next_open)`` at a room-clock instant.

    Only configured holidays close the market (see ``market_session.py``); when
    game time is disabled the market is always trading.  ``next_open`` is the
    first instant of the next non-holiday game day.
    """
    cfg = load_game_time_config_from_env()
    if not cfg.enabled:
        return True, now_dt
    day_seconds = max(1, int(cfg.seconds_per_game_day))
    epoch = cfg.epoch_utc
    elapsed = (now_dt - epoch).total_seconds()
    day_index = max(0, int(elapsed // day_seconds))
    if not is_holiday(cfg=cfg, day_index=day_index):
        return True, now_dt
    next_day = day_index + 1
    for _ in range(3660):
        if not is_holiday(cfg=cfg, day_index=next_day):
            break
        next_day += 1
    next_open = epoch + timedelta(seconds=next_day * day_seconds)
    return False, next_open


def next_market_open(now_dt: datetime) -> datetime:
    """Next room-clock market open at/after ``now_dt``."""
    trading, next_open = _market_session_at(now_dt)
    return now_dt if trading else next_open


# ---------------------------------------------------------------------------
# Default reaction handlers
# ---------------------------------------------------------------------------

def _fallback_reaction_handler(
    runner: Any, task: Mapping[str, Any], now_dt: datetime
) -> dict[str, Any]:
    """Temporary deterministic fallback before ``process_scheduled_reaction`` lands.

    It still defers closed-market work to the next open and only calls the real
    runner's immediate methods (a single-cohort proxy for broadcasts) — never
    touches accounts directly.  Results are marked ``fallback=True``; formal M1
    acceptance requires the real ``process_scheduled_reaction``.
    """
    payload = dict(task.get("payload") or {})
    kind = str(task.get("kind") or "")
    expires_at = task.get("expires_at")
    if expires_at and str(expires_at) <= iso_utc(now_dt):
        return {"status": "MISSED", "outcome": "EXPIRED", "reason": "EXPIRED"}
    trading, next_open = _market_session_at(now_dt)
    if not trading:
        if expires_at and str(expires_at) <= iso_utc(next_open):
            return {"status": "MISSED", "outcome": "EXPIRED", "reason": "EXPIRED_BEFORE_OPEN"}
        return {
            "status": "DEFERRED",
            "due_at": iso_utc(next_open),
            "reason": "MARKET_CLOSED",
        }
    event_data = payload.get("trigger_event")
    if not isinstance(event_data, Mapping):
        return {
            "status": "MISSED",
            "outcome": "INVALID_TASK",
            "reason": "MISSING_TRIGGER_EVENT",
        }
    try:
        event = _event_from_dict(event_data)
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "MISSED",
            "outcome": "INVALID_TASK",
            "reason": f"INVALID_TRIGGER_EVENT: {type(exc).__name__}: {exc}",
        }
    if kind == KIND_REACTION_BOT_BROADCAST:
        cohort_id = str(payload.get("cohort_id") or task.get("cohort_id") or "")
        cohort = next(
            (c for c in _cohorts_of(runner) if _cohort_field(c, "cohort_id") == cohort_id),
            None,
        )
        if cohort is None:
            return {
                "status": "MISSED",
                "outcome": "SKIPPED_UNKNOWN_COHORT",
                "reason": f"cohort {cohort_id!r} not available",
            }
        if payload.get("attention") is False:
            return {
                "status": "DONE",
                "outcome": "SKIPPED_ATTENTION",
                "reason": "attention draw missed",
                "cohort_id": cohort_id,
            }
        proxy = copy.copy(runner)
        proxy._cohorts = [cohort]
        events = _resolve_awaitable(proxy.maybe_react(broadcast_event=event, force=True))
        return {
            "status": "DONE",
            "outcome": "FALLBACK_BROADCAST",
            "cohort_id": cohort_id,
            "events": list(events or []),
            "fallback": True,
        }
    if kind == KIND_REACTION_BOT_DELIVERY:
        target = str(payload.get("to_player_id") or task.get("target_id") or "")
        if target not in _cohort_accounts(runner):
            return {
                "status": "MISSED",
                "outcome": "SKIPPED_NON_BOT_TARGET",
                "reason": target,
            }
        events = _resolve_awaitable(runner.react_to_delivery(delivery_event=event))
        return {
            "status": "DONE",
            "outcome": "FALLBACK_DELIVERY",
            "target_id": target,
            "events": list(events or []),
            "fallback": True,
        }
    if kind == KIND_REACTION_MM:
        return {
            "status": "MISSED",
            "outcome": "SKIPPED_MM_HANDLER_UNAVAILABLE",
            "reason": "market-bots MM handler not installed",
        }
    return {
        "status": "MISSED",
        "outcome": "UNSUPPORTED_KIND",
        "reason": kind,
    }


def _run_reaction_handler(
    runner: Any, task: Mapping[str, Any], now_dt: datetime
) -> dict[str, Any]:
    method = getattr(runner, "process_scheduled_reaction", None)
    if callable(method):
        out = _resolve_awaitable(_call_with_supported_kwargs(method, task=task, now=now_dt))
        if out is None:
            return {"status": "DONE", "outcome": "HANDLED"}
        if isinstance(out, Mapping):
            return dict(out)
        if isinstance(out, (list, tuple)):
            return {"status": "DONE", "events": list(out)}
        return {"status": "DONE", "value": out}
    return _fallback_reaction_handler(runner, task, now_dt)


def default_handlers(runner: Any) -> dict[str, Handler]:
    """Handlers for the bot/MM reaction kinds bound to one runner.

    ``process_scheduled_reaction`` is always preferred; the fallback only runs
    when market-bots has not provided it (and records ``fallback=True`` so
    acceptance tests can reject fallback-based evidence).
    """
    if runner is None:
        return {}

    def _handler(task: Mapping[str, Any], now: datetime) -> dict[str, Any]:
        return _run_reaction_handler(runner, task, now)

    handlers: dict[str, Handler] = {kind: _handler for kind in REACTION_KINDS}
    # Optional modules own their task kinds (M2-A propagation auto-registers on
    # import; M2-B/M3 expose ``TIME_TASK_HANDLERS``).  Merge them here so the
    # production tick/queue wires promotion batches, suppression releases and
    # lifecycle/inspection tasks without a second registration path.  Missing
    # modules are expected in milestone-isolated checkouts/tests.
    for module_name in (
        "ifrontier.services.news_propagation",
        "ifrontier.services.news_promotion",
        "ifrontier.services.news_suppression",
        "ifrontier.services.news_history",
        "ifrontier.services.news_lifecycle",
        "ifrontier.services.news_attention",
        "ifrontier.services.news_inspection",
    ):
        try:
            module = importlib.import_module(module_name)
        except Exception:  # noqa: BLE001 - optional until that milestone lands
            continue
        ensure = getattr(module, "ensure_time_registration", None)
        if callable(ensure):
            try:
                ensure()
            except Exception:  # noqa: BLE001 - optional module wiring
                pass
        extra = getattr(module, "TIME_TASK_HANDLERS", None)
        if not isinstance(extra, Mapping):
            continue
        for kind, fn in extra.items():
            if callable(fn) and str(kind) not in handlers:
                handlers[str(kind)] = fn  # type: ignore[assignment]
    return handlers


__all__ = [
    "default_handlers",
    "enqueue_reactor",
    "next_market_open",
    "schedule_broadcast_reactions",
    "schedule_delivery_reaction",
]
