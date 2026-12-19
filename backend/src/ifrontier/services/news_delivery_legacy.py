"""Bridge from the legacy player-facing delivery routes to unified delivery.

``POST /news/propagate`` (free social propagation and paid promotion) and
``POST /news/broadcast`` predate the delivery-plan runner.  They keep their
legacy request/response contracts, permissions and pricing, but now write the
same concrete delivery records as an authored plan:

* targeted promotion deliveries go through the shared
  :func:`news_delivery_runner.deliver_targeted_recipient` helper and record a
  unified ``news_delivery_receipts`` row (produced/delivered/effective times,
  channel ``promotion``/``private``, selection source, ``is_new``);
* each successful legacy write records an observational
  ``news_delivery_plans``/``news_delivery_steps`` pair whose ``plan_id`` starts
  with ``legacy:``, whose ``owner_card_id`` is ``NULL`` and whose
  ``target_card_id`` is synthetic (``legacy:<variant_id>``).  Those markers make
  the record distinguishable from an authored scenario plan so
  ``advance_deliveries``, ``legacy_delivery_suppressed`` and
  ``_delivery_plan_controls`` never treat it as an authored step;
* bot reactions run through the shared :func:`news_delivery_runner.react_once`
  marker/correlation gate (``news.delivery.reacted``) after the business
  transaction commits.  The marker key is the exposure (legacy plan/step +
  variant + target), so a retry or crash convergence never fires the same
  exposure twice; a fresh exposure still runs the reactor once (attention and
  the ordinary cheap rule may react again, while once-only system guidance is
  consumed atomically by its own issuance/account ledger and cannot stack).

Private recipients are only exposed to their own observer receipts and to the
trusted host timeline; the legacy HTTP responses and public feed never include
recipient lists, hidden truth or parent version text.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import random
import sqlite3
from typing import Any, Callable, Iterable, Mapping
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from ifrontier.core.logger import get_logger
from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_delivery as nd_db
from ifrontier.infra.sqlite.db import get_connection, transaction
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import spend_cash as ledger_spend_cash
from ifrontier.services.auth import identity_variants, same_actor
from ifrontier.services import news_time
from ifrontier.services.news import NewsService
from ifrontier.services.news_access import can_read_variant, is_trusted_system_actor
from ifrontier.services.news_delivery_runner import (
    _step_event,
    _variant_produced_at,
    deliver_targeted_recipient,
    react_once,
)
from ifrontier.services.news_delivery_spec import (
    CHANNEL_BROADCAST,
    CHANNEL_PRIVATE,
    CHANNEL_PROMOTION,
    _DELIVERED_EVENT_TYPES,
    _event_type_row,
    _iso,
    _parse_stored,
    _resolve_now,
    _stored_event_to_envelope,
    delivery_correlation_id,
)

_log = get_logger(__name__)

LEGACY_PLAN_PREFIX = "legacy:"
LEGACY_PROMOTE_STEP = "promote"
LEGACY_BROADCAST_STEP = "broadcast"
LEGACY_PROMOTE_ENDPOINT = "POST /news/propagate"
LEGACY_BROADCAST_ENDPOINT = "POST /news/broadcast"
PROMOTION_REASON = "PAID_PROMOTION"
SOCIAL_REASON = "SOCIAL_PROPAGATION"


# ---------------------------------------------------------------------------
# Identity / plan id helpers
# ---------------------------------------------------------------------------


def _canonical_actor(actor: Any) -> str:
    ids = sorted(identity_variants(actor))
    for candidate in ids:
        if candidate.startswith("user:"):
            return candidate
    return ids[0] if ids else str(actor or "").strip().lower()


def _canonical_correlation(correlation_id: Any) -> str | None:
    if correlation_id is None:
        return None
    text = str(correlation_id).strip()
    if not text:
        return None
    try:
        return str(UUID(text))
    except (TypeError, ValueError):
        return text


def legacy_promotion_plan_id(
    *, actor: Any, request_key: str | None = None, correlation_id: Any = None
) -> str:
    """Deterministic campaign id for one legacy promotion request.

    A keyed request (or one carrying a stable correlation id) maps to the same
    campaign on retry, so an interrupted request cannot charge or deliver twice.
    """
    key = str(request_key or "").strip()
    if key:
        basis = f"{_canonical_actor(actor)}|{key}"
        digest = uuid5(NAMESPACE_URL, f"ifrontier:legacy-promote:{basis}")
        return f"{LEGACY_PLAN_PREFIX}promote:{digest}"
    corr = _canonical_correlation(correlation_id)
    if corr:
        return f"{LEGACY_PLAN_PREFIX}promote:corr:{corr}"
    return f"{LEGACY_PLAN_PREFIX}promote:run:{uuid4()}"


def legacy_broadcast_plan_id(correlation_id: Any) -> str:
    corr = _canonical_correlation(correlation_id) or str(uuid4())
    return f"{LEGACY_PLAN_PREFIX}broadcast:{corr}"


def is_legacy_plan_id(plan_id: Any) -> bool:
    return str(plan_id or "").startswith(LEGACY_PLAN_PREFIX)


# ---------------------------------------------------------------------------
# Bot reaction bridge (shared react_once markers)
# ---------------------------------------------------------------------------


def legacy_reactor(runner: Any) -> Callable[..., list[EventEnvelopeJson]] | None:
    """Adapt a ``CommonBotEmergencyRunner`` into a sync ``react_once`` reactor.

    ``react_to_delivery`` is async; this adapter runs it in a fresh event loop
    (the legacy service and routes invoke the reactor from a worker thread or
    the request thread, never from inside a running loop).  Sync test doubles
    and already-awaitable results are both tolerated.

    In ``timed`` mode (the default) the reactor instead records a delayed
    per-cohort/per-recipient task and returns ``[]``: the legacy route only
    *exposes* the version, and the due handler performs the judgment later.
    ``react_once`` still writes its marker (meaning "queued", not "judged"), so
    replays are idempotent and never block the due handler.  ``legacy`` mode
    keeps the historical immediate behaviour.
    """
    if runner is None:
        return None
    if news_time.is_timed_mode():
        return news_time.enqueue_reactor(runner)

    def _react(**kwargs: Any) -> list[EventEnvelopeJson]:
        if "broadcast_event" in kwargs:
            fn = getattr(runner, "maybe_react", None)
            if not callable(fn):
                return []
            out = fn(broadcast_event=kwargs["broadcast_event"])
        elif "delivery_event" in kwargs:
            fn = getattr(runner, "react_to_delivery", None)
            if not callable(fn):
                return []
            out = fn(delivery_event=kwargs["delivery_event"])
        else:
            return []
        if inspect.isawaitable(out):
            out = asyncio.run(out)
        return list(out or [])

    _react.__ifrontier_runner__ = runner  # type: ignore[attr-defined]
    return _react


def _default_reactor(news_service: Any, event_store: SqliteEventStore) -> Callable[..., list[EventEnvelopeJson]]:
    """Default real bot runner for direct service callers (no API runner given)."""
    from ifrontier.services.commonbot_emergency import CommonBotEmergencyRunner
    from ifrontier.services.market_analytics import get_market_trends

    runner = CommonBotEmergencyRunner(
        news=news_service,
        event_store=event_store,
        market_data_provider=lambda symbols: get_market_trends(symbols=symbols),
    )
    return legacy_reactor(runner) or (lambda **_: [])


def _cohort_accounts(reactor: Any) -> set[str]:
    runner = getattr(reactor, "__ifrontier_runner__", None)
    if runner is None:
        return set()
    try:
        cohorts = getattr(runner, "_cohorts", None) or []
    except Exception:
        return set()
    accounts: set[str] = set()
    for cohort in cohorts:
        account = getattr(cohort, "account_id", None)
        if account is None and isinstance(cohort, Mapping):
            account = cohort.get("account_id")
        if account:
            accounts.add(str(account))
    return accounts


def _is_bot_target(user_id: Any, cohort_accounts: set[str]) -> bool:
    uid = str(user_id or "").strip()
    if not uid:
        return False
    return uid in cohort_accounts or uid.lower().startswith("bot:")


def run_promotion_reactions(
    *,
    plan_id: str,
    reactor: Callable[..., Any] | None,
    now: Any = None,
    event_store: SqliteEventStore | None = None,
) -> list[EventEnvelopeJson]:
    """Run once-per-exposure delivery reactions for a legacy promotion plan.

    Only real deliveries written by this exposure (``is_new``) to a bot/cohort
    account trigger the reactor; a fresh exposure gets a fresh marker, while a
    retry of the same exposure converges on the existing marker.
    """
    if reactor is None:
        return []
    now_dt = _resolve_now(now)
    store = event_store or SqliteEventStore()
    cohorts = _cohort_accounts(reactor)
    emitted: list[EventEnvelopeJson] = []
    try:
        receipts = nd_db.list_receipts(plan_id=str(plan_id), step_id=LEGACY_PROMOTE_STEP)
    except Exception:
        return []
    for receipt in receipts:
        if not receipt.get("is_new"):
            continue
        user_id = str(receipt.get("user_id") or "")
        if not _is_bot_target(user_id, cohorts):
            continue
        event = find_delivered_event_by_delivery_id(str(receipt.get("delivery_id") or ""))
        if event is None:
            continue
        try:
            emitted.extend(
                react_once(
                    plan_id=str(plan_id),
                    step_id=LEGACY_PROMOTE_STEP,
                    variant_id=str(receipt.get("variant_id") or ""),
                    target=user_id,
                    correlation_id=event.correlation_id,
                    event=event,
                    kind="delivery",
                    reactor=reactor,
                    now=now_dt,
                    event_store=store,
                )
            )
        except Exception:
            _log.exception("Legacy promotion reaction failed for %s/%s", plan_id, user_id)
    return emitted


def run_broadcast_reaction(
    *,
    plan_id: str,
    event: EventEnvelopeJson | None,
    reactor: Callable[..., Any] | None,
    now: Any = None,
    event_store: SqliteEventStore | None = None,
) -> list[EventEnvelopeJson]:
    """Run the once-only broadcast reaction for one broadcast exposure."""
    if reactor is None or event is None:
        return []
    payload = event.payload or {}
    variant_id = str(payload.get("variant_id") or "")
    if not variant_id:
        return []
    try:
        emitted = react_once(
            plan_id=str(plan_id),
            step_id=LEGACY_BROADCAST_STEP,
            variant_id=variant_id,
            target="__broadcast__",
            correlation_id=event.correlation_id,
            event=event,
            kind="broadcast",
            reactor=reactor,
            now=_resolve_now(now),
            event_store=event_store or SqliteEventStore(),
        )
        try:
            # Best-effort first-receipt hook for downstream time work
            # (e.g. viral-flow natural-forward opportunities) after the legacy
            # broadcast route; idempotent on replay/convergence.
            news_time.notify_broadcast_hooks(
                broadcast_event=event,
                delivered_count=int((event.payload or {}).get("delivered_count") or 0),
                now=_resolve_now(now),
            )
        except Exception:
            _log.exception("Legacy broadcast hook dispatch failed for %s", plan_id)
        return emitted
    except Exception:
        _log.exception("Legacy broadcast reaction failed for %s", plan_id)
        return []


# ---------------------------------------------------------------------------
# Event lookup used by replay convergence
# ---------------------------------------------------------------------------


def event_by_id(event_id: Any) -> EventEnvelopeJson | None:
    if not event_id:
        return None
    try:
        row = get_connection().execute(
            "SELECT event_id, event_type, occurred_at, correlation_id, actor_json, payload_json "
            "FROM events WHERE event_id = ? LIMIT 1",
            (str(event_id),),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return _stored_event_to_envelope(_event_type_row(row)) if row is not None else None


def find_delivered_event_by_delivery_id(delivery_id: str) -> EventEnvelopeJson | None:
    """Locate the persisted ``news.delivered`` event for one delivery row."""
    if not delivery_id:
        return None
    marks = ",".join("?" for _ in _DELIVERED_EVENT_TYPES)
    base = (
        "SELECT event_id, event_type, occurred_at, correlation_id, actor_json, payload_json "
        f"FROM events WHERE event_type IN ({marks})"
    )
    rows: list[Any] = []
    try:
        rows = get_connection().execute(
            base + " AND json_extract(payload_json, '$.delivery_id') = ? ORDER BY rowid ASC LIMIT 1",
            (*_DELIVERED_EVENT_TYPES, str(delivery_id)),
        ).fetchall()
    except sqlite3.OperationalError:
        try:
            rows = get_connection().execute(
                base + " ORDER BY rowid DESC LIMIT 5000", _DELIVERED_EVENT_TYPES
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
    for row in rows:
        data = _event_type_row(row)
        if str((data.get("payload") or {}).get("delivery_id") or "") == str(delivery_id):
            return _stored_event_to_envelope(data)
    return None


def _broadcast_event_from_replay(replayed: Any) -> EventEnvelopeJson | None:
    """Resolve the persisted broadcast event carried by a cached replay response."""
    body: Any = getattr(replayed, "body", replayed)
    if isinstance(body, (bytes, bytearray)):
        try:
            body = json.loads(bytes(body).decode("utf-8"))
        except Exception:
            return None
    if not isinstance(body, Mapping):
        return None
    event = event_by_id(body.get("event_id"))
    if event is not None:
        return event
    corr = body.get("correlation_id")
    if corr:
        try:
            row = news_db.find_broadcast_event_by_correlation(str(corr))
        except Exception:
            row = None
        if row is not None:
            return _stored_event_to_envelope(_event_type_row(row))
    return None


def converge_broadcast_reaction(
    replayed: Any,
    *,
    reactor: Callable[..., Any] | None,
    now: Any = None,
    event_store: SqliteEventStore | None = None,
) -> list[EventEnvelopeJson]:
    """Converge the broadcast reaction after a cached/replayed response."""
    event = _broadcast_event_from_replay(replayed)
    if event is None:
        return []
    plan_id = legacy_broadcast_plan_id(event.correlation_id)
    return run_broadcast_reaction(
        plan_id=plan_id, event=event, reactor=reactor, now=now, event_store=event_store
    )


def converge_promotion_reactions(
    *,
    actor: Any,
    request_key: str | None,
    reactor: Callable[..., Any] | None,
    correlation_id: Any = None,
    now: Any = None,
    event_store: SqliteEventStore | None = None,
) -> list[EventEnvelopeJson]:
    """Converge pending promotion reactions for a replayed keyed request."""
    if not request_key or reactor is None:
        return []
    plan_id = legacy_promotion_plan_id(
        actor=actor, request_key=request_key, correlation_id=correlation_id
    )
    return run_promotion_reactions(
        plan_id=plan_id, reactor=reactor, now=now, event_store=event_store
    )


# ---------------------------------------------------------------------------
# Plan / step recording (observational, owned by the legacy route itself)
# ---------------------------------------------------------------------------


def _ensure_legacy_plan(
    *,
    plan_id: str,
    story_key: str,
    endpoint: str,
    step_id: str,
    variant_id: str,
    channel: str,
    now_iso: str,
) -> bool:
    """Create the observational plan+step once; return True when created."""
    if nd_db.get_plan(plan_id) is not None:
        return False
    synthetic_target = f"{LEGACY_PLAN_PREFIX}variant:{variant_id}"
    plan_config = {
        "plan_id": plan_id,
        "story_key": story_key,
        "legacy": True,
        "endpoint": endpoint,
        "steps": [
            {
                "step_id": step_id,
                "target_card_id": synthetic_target,
                "version": "first",
                "channel": channel,
            }
        ],
    }
    nd_db.insert_plan(
        plan_id=plan_id,
        story_key=story_key,
        owner_card_id=None,
        plan_json=json.dumps(plan_config, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        abort_if_json="[]",
        t0=now_iso,
        status="ACTIVE",
        now=now_iso,
    )
    nd_db.insert_step(
        plan_id=plan_id,
        step_id=step_id,
        target_card_id=synthetic_target,
        version_role="first",
        channel=channel,
        now=now_iso,
    )
    return True


def _finalize_legacy_step(
    *,
    plan_id: str,
    step_id: str,
    status: str,
    decision: Mapping[str, Any],
    timings: Mapping[str, Any],
    variant_id: str,
    delivered_count: int,
    shortfall: int,
    reason: str | None,
    plan_status: str,
    now_iso: str,
    now_dt: Any,
    event_store: SqliteEventStore,
) -> None:
    nd_db.update_step(
        plan_id,
        step_id,
        status=status,
        decision=dict(decision),
        produced_at=timings.get("produced_at"),
        delivered_at=timings.get("delivered_at"),
        effective_at=timings.get("effective_at"),
        published_at=timings.get("published_at"),
        variant_id=variant_id,
        delivered_count=int(delivered_count),
        shortfall=int(shortfall),
        reason=reason,
        now=now_iso,
    )
    nd_db.update_plan_status(
        plan_id,
        plan_status,
        t0=timings.get("delivered_at") or now_iso,
        now=now_iso,
    )
    _step_event(
        event_store,
        plan_id=plan_id,
        step_id=step_id,
        status=status,
        decision=dict(decision),
        now=now_dt,
        variant_id=variant_id,
    )


def _min_timing(rows: Iterable[Mapping[str, Any]], key: str) -> str | None:
    values: list[tuple[Any, str]] = []
    for row in rows:
        raw = row.get(key)
        if not raw:
            continue
        parsed = _parse_stored(raw)
        if parsed is not None:
            values.append((parsed, str(raw)))
    if not values:
        return None
    values.sort(key=lambda item: item[0])
    return values[0][1]


def record_legacy_promotion(
    *,
    plan_id: str,
    variant_id: str,
    variant_row: Mapping[str, Any],
    actor: str,
    selected: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    requested_limit: int,
    charge_cash: float,
    per_delivery_cost: float,
    budget_cash: float | None,
    response_correlation: Any,
    visibility_level: str = "NORMAL",
    shortfall_reason: str | None = None,
    now: Any = None,
    event_store: SqliteEventStore | None = None,
) -> dict[str, Any]:
    """Write the terminal legacy promotion plan/step (inside the caller's tx)."""
    now_dt = _resolve_now(now)
    now_iso = _iso(now_dt)
    store = event_store or SqliteEventStore()
    paid = budget_cash is not None
    channel = CHANNEL_PROMOTION if paid else CHANNEL_PRIVATE
    reason = PROMOTION_REASON if paid else SOCIAL_REASON
    delivered_rows = [r for r in rows if r.get("delivery_id")]
    new_deliveries = len([r for r in rows if r.get("is_new")])
    delivered_count = len(delivered_rows)
    selected_count = len(selected)
    shortfall = max(0, selected_count - delivered_count)
    if delivered_count == 0:
        status = "UNFILLED"
        plan_status = "PARTIAL"
        reason_text = shortfall_reason or "NO_QUALIFIED_OBSERVER"
    elif delivered_count < selected_count:
        status = "PARTIAL"
        plan_status = "PARTIAL"
        reason_text = shortfall_reason
    else:
        status = "DELIVERED"
        plan_status = "COMPLETED"
        reason_text = None
    produced_at = _variant_produced_at(str(variant_id))
    timings = {
        "produced_at": _iso(produced_at) if produced_at else None,
        "delivered_at": _min_timing(delivered_rows, "delivered_at"),
        "effective_at": _min_timing(delivered_rows, "effective_at"),
        "published_at": None,
    }
    decision = {
        "legacy": True,
        "endpoint": LEGACY_PROMOTE_ENDPOINT,
        "channel": channel,
        "delivery_reason": reason,
        "visibility_level": str(visibility_level or "NORMAL"),
        "variant_id": str(variant_id),
        "actor_id": str(actor),
        "requested_limit": int(requested_limit),
        "selected_count": selected_count,
        "delivered_count": delivered_count,
        "new_deliveries": new_deliveries,
        "charge_cash": float(charge_cash),
        "per_delivery_cost": float(per_delivery_cost),
        "budget_cash": float(budget_cash) if budget_cash is not None else None,
        "shortfall": shortfall,
        "shortfall_reason": reason_text,
        "correlation_id": _canonical_correlation(response_correlation),
        "selected": [
            {"user_id": str(item.get("user_id") or ""), "source": str(item.get("source") or "")}
            for item in selected
        ],
    }
    created = _ensure_legacy_plan(
        plan_id=plan_id,
        story_key=plan_id,
        endpoint=LEGACY_PROMOTE_ENDPOINT,
        step_id=LEGACY_PROMOTE_STEP,
        variant_id=str(variant_id),
        channel=channel,
        now_iso=now_iso,
    )
    if created:
        _finalize_legacy_step(
            plan_id=plan_id,
            step_id=LEGACY_PROMOTE_STEP,
            status=status,
            decision=decision,
            timings=timings,
            variant_id=str(variant_id),
            delivered_count=delivered_count,
            shortfall=shortfall,
            reason=reason_text,
            plan_status=plan_status,
            now_iso=now_iso,
            now_dt=now_dt,
            event_store=store,
        )
    return {"plan_id": plan_id, "status": status, "timings": timings, "decision": decision}


def record_legacy_broadcast(
    *,
    plan_id: str,
    variant_id: str,
    event: EventEnvelopeJson,
    delivered_count: int,
    requested_channel: str,
    visibility_level: str,
    actor_id: str,
    replayed: bool = False,
    now: Any = None,
    event_store: SqliteEventStore | None = None,
) -> dict[str, Any]:
    """Write the terminal legacy broadcast plan/step (inside the caller's tx)."""
    now_dt = _resolve_now(now)
    now_iso = _iso(now_dt)
    store = event_store or SqliteEventStore()
    if nd_db.get_plan(plan_id) is not None:
        step = nd_db.get_step(plan_id, LEGACY_BROADCAST_STEP) or {}
        return {
            "plan_id": plan_id,
            "status": step.get("status"),
            "timings": {
                "produced_at": step.get("produced_at"),
                "delivered_at": step.get("delivered_at"),
                "effective_at": step.get("effective_at"),
                "published_at": step.get("published_at"),
            },
            "decision": step.get("decision") or {},
            "replayed": True,
        }
    payload = event.payload or {}
    broadcast_dt = _parse_stored(event.occurred_at) or now_dt
    produced_at = _variant_produced_at(str(variant_id))
    timings = {
        "produced_at": _iso(produced_at) if produced_at else None,
        "delivered_at": _iso(broadcast_dt),
        "effective_at": _iso(broadcast_dt),
        "published_at": _iso(broadcast_dt),
    }
    decision = {
        "legacy": True,
        "endpoint": LEGACY_BROADCAST_ENDPOINT,
        "channel": CHANNEL_BROADCAST,
        "broadcast_channel": str(requested_channel or payload.get("channel") or ""),
        "visibility_level": str(visibility_level or ""),
        "variant_id": str(variant_id),
        "actor_id": str(actor_id or ""),
        "broadcast_event_id": str(event.event_id),
        "delivered_count": int(delivered_count),
        "replayed": bool(replayed),
        "shortfall": 0,
        "shortfall_reason": None,
    }
    created = _ensure_legacy_plan(
        plan_id=plan_id,
        story_key=plan_id,
        endpoint=LEGACY_BROADCAST_ENDPOINT,
        step_id=LEGACY_BROADCAST_STEP,
        variant_id=str(variant_id),
        channel=CHANNEL_BROADCAST,
        now_iso=now_iso,
    )
    if created:
        _finalize_legacy_step(
            plan_id=plan_id,
            step_id=LEGACY_BROADCAST_STEP,
            status="DELIVERED",
            decision=decision,
            timings=timings,
            variant_id=str(variant_id),
            delivered_count=int(delivered_count),
            shortfall=0,
            reason=None,
            plan_status="COMPLETED",
            now_iso=now_iso,
            now_dt=now_dt,
            event_store=store,
        )
    return {"plan_id": plan_id, "status": "DELIVERED", "timings": timings, "decision": decision}


# ---------------------------------------------------------------------------
# Paid / social promotion entry
# ---------------------------------------------------------------------------


def _zero_outcome(
    *,
    plan_id: str,
    requested_limit: int,
    correlation_id: Any = None,
) -> dict[str, Any]:
    return {
        "delivered": 0,
        "events": [],
        "plan_id": plan_id,
        "step_id": LEGACY_PROMOTE_STEP,
        "correlation_id": correlation_id,
        "charge_cash": 0.0,
        "per_delivery_cost": 0.0,
        "budget_cash": None,
        "requested_limit": int(requested_limit),
        "selected": [],
        "receipts": [],
        "reaction_events": [],
        "replayed": False,
    }


def _outcome_from_existing_promotion_plan(
    *, plan_id: str, requested_limit: int
) -> dict[str, Any]:
    """Reconstruct the first result of a campaign that already committed."""
    step = nd_db.get_step(plan_id, LEGACY_PROMOTE_STEP) or {}
    decision = step.get("decision") or {}
    receipts = nd_db.list_receipts(plan_id=plan_id, step_id=LEGACY_PROMOTE_STEP)
    events: list[EventEnvelopeJson] = []
    for receipt in receipts:
        if not receipt.get("is_new"):
            continue
        event = find_delivered_event_by_delivery_id(str(receipt.get("delivery_id") or ""))
        if event is not None:
            events.append(event)
    corr_raw = decision.get("correlation_id")
    corr: Any = None
    if corr_raw:
        try:
            corr = UUID(str(corr_raw))
        except (TypeError, ValueError):
            corr = corr_raw
    selected = list(decision.get("selected") or [
        {"user_id": str(r.get("user_id") or ""), "source": str(r.get("selection_source") or "")}
        for r in receipts
    ])
    return {
        "delivered": int(decision.get("new_deliveries") if decision.get("new_deliveries") is not None else len(events)),
        "events": events,
        "plan_id": plan_id,
        "step_id": LEGACY_PROMOTE_STEP,
        "correlation_id": corr,
        "charge_cash": float(decision.get("charge_cash") or 0.0),
        "per_delivery_cost": float(decision.get("per_delivery_cost") or 0.0),
        "budget_cash": decision.get("budget_cash"),
        "requested_limit": int(requested_limit),
        "selected": selected,
        "receipts": receipts,
        "reaction_events": [],
        "replayed": True,
    }


def _select_promotion_recipients(
    news_service: Any,
    *,
    from_actor: str,
    limit: int,
    paid: bool,
) -> list[dict[str, Any]]:
    """Legacy recipient selection: followers first, then paid random fill."""
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        followers = news_db.list_followers(followee_id=from_actor, limit=int(limit))
    except Exception:
        followers = []
    for raw in followers:
        uid = str(raw or "").strip()
        if not uid or uid in seen or same_actor(uid, from_actor):
            continue
        seen.add(uid)
        selected.append({"user_id": uid, "source": "followers_of"})
    if paid and len(selected) < limit:
        try:
            users = list(news_service.list_users(limit=5000) or [])
        except Exception:
            users = []
        candidates = [
            str(u) for u in users
            if str(u or "").strip()
            and str(u) not in seen
            and not same_actor(u, from_actor)
        ]
        random.shuffle(candidates)
        for uid in candidates[: max(0, int(limit) - len(selected))]:
            if uid in seen:
                continue
            seen.add(uid)
            selected.append({"user_id": uid, "source": "any_user"})
    return selected


def paid_promote_variant(
    news_service: Any,
    *,
    variant_id: str,
    from_actor_id: str,
    limit: int = 50,
    spend_cash: float | None = None,
    visibility_level: str = "NORMAL",
    request_key: str | None = None,
    correlation_id: Any = None,
    now: Any = None,
    reactor: Callable[..., Any] | None = None,
    event_store: SqliteEventStore | None = None,
    commit_hook: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Reusable production entry for legacy paid promotion / social propagation.

    ``spend_cash=None`` is free social propagation (``SOCIAL_PROPAGATION``);
    ``spend_cash>0`` is paid promotion (``PAID_PROMOTION``) priced by the
    existing depth-scaled per-delivery formula and charged through the real
    ledger only for deliveries actually written.  The function owns its
    transaction (including the optional ``commit_hook`` used by the HTTP route
    to persist the idempotency result atomically) and runs bot reactions after
    commit.  Call it standalone (or from a worker thread), not while holding an
    unrelated DB transaction.  Actor id only: HTTP token auth stays in the
    route, which also enforces the out-player guard.
    """
    requested_limit = int(limit)
    actor = str(from_actor_id or "").strip()
    plan_id = legacy_promotion_plan_id(
        actor=actor, request_key=request_key, correlation_id=correlation_id
    )
    if requested_limit <= 0:
        # Legacy compatibility: a non-positive limit was a pure no-op response
        # (before sender/value checks and without any charge or plan row).
        zero = _zero_outcome(
            plan_id=plan_id, requested_limit=requested_limit, correlation_id=correlation_id
        )
        if commit_hook is not None:
            commit_hook(zero)
        return zero
    variant = news_db.get_variant(str(variant_id))
    if not variant or not variant.get("card_id"):
        raise ValueError("variant not found")
    if not actor:
        raise ValueError("from_actor_id is required")
    if not is_trusted_system_actor(actor) and not can_read_variant(actor, variant):
        raise ValueError("variant not accessible to sender")
    paid = spend_cash is not None
    budget = float(spend_cash) if paid else None
    if paid and float(budget) <= 0:
        raise ValueError("spend_cash must be > 0")
    nd_db.ensure_schema()
    store = event_store or SqliteEventStore()

    existing = nd_db.get_plan(plan_id)
    if existing is not None:
        outcome = _outcome_from_existing_promotion_plan(
            plan_id=plan_id, requested_limit=requested_limit
        )
        effective_reactor = reactor or _default_reactor(news_service, store)
        outcome["reaction_events"] = run_promotion_reactions(
            plan_id=plan_id, reactor=effective_reactor, now=now, event_store=store
        )
        if commit_hook is not None:
            commit_hook(outcome)
        return outcome

    depth = int(variant.get("mutation_depth") or 0)
    per_delivery_cost = 0.0
    effective_limit = requested_limit
    shortfall_reason: str | None = None
    if paid:
        base_unit = float(os.getenv("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY") or "500.0")
        mutation_mult = float(os.getenv("IF_NEWS_PROPAGATE_MUTATION_MULT") or "1.0")
        per_delivery_cost = base_unit * (1.0 + (float(depth) * mutation_mult))
        affordable = int(float(budget) // per_delivery_cost) if per_delivery_cost > 0 else requested_limit
        if affordable < 0:
            affordable = 0
        if affordable < effective_limit:
            effective_limit = affordable
        if effective_limit <= 0:
            shortfall_reason = "BUDGET_TOO_LOW"

    selected = (
        _select_promotion_recipients(
            news_service, from_actor=actor, limit=int(effective_limit), paid=paid
        )
        if effective_limit > 0
        else []
    )
    now_dt = _resolve_now(now)
    if not selected and shortfall_reason is None:
        shortfall_reason = "NO_QUALIFIED_OBSERVER"
    reason = PROMOTION_REASON if paid else SOCIAL_REASON
    channel = CHANNEL_PROMOTION if paid else CHANNEL_PRIVATE
    produced_at = _variant_produced_at(str(variant_id))

    rows: list[dict[str, Any]] = []
    events: list[EventEnvelopeJson] = []
    charge_cash = 0.0
    # Idempotency result persistence (route hook) shares this transaction: the
    # business rows and the replayable response commit or roll back together.
    with transaction():
        for entry in selected:
            user_id = str(entry["user_id"])
            corr = delivery_correlation_id(plan_id, LEGACY_PROMOTE_STEP, str(variant_id), user_id)
            try:
                outcome_row = deliver_targeted_recipient(
                    plan_id=plan_id,
                    step_id=LEGACY_PROMOTE_STEP,
                    channel=channel,
                    variant_id=str(variant_id),
                    user_id=user_id,
                    from_actor=actor,
                    visibility=str(visibility_level or "NORMAL"),
                    reason=reason,
                    correlation_id=corr,
                    selection_source=str(entry["source"]),
                    produced_at=produced_at,
                    effective_delay_seconds=0,
                    news_service=news_service,
                    now=now_dt,
                )
            except ValueError:
                # Existing legacy behaviour: one bad recipient never aborts the
                # batch, and a failed delivery is never charged.
                continue
            rows.append(outcome_row)
            if outcome_row.get("event") is not None:
                events.append(outcome_row["event"])
        if paid and per_delivery_cost > 0 and events:
            total_cost = per_delivery_cost * float(len(events))
            if total_cost > 0:
                ledger_spend_cash(account_id=actor, amount=float(total_cost), event_id=str(uuid4()))
                charge_cash = total_cost
        if len(rows) < len(selected) and shortfall_reason is None:
            shortfall_reason = "DELIVERY_FAILED"
        response_corr = correlation_id if correlation_id is not None else (
            events[0].correlation_id if events else None
        )
        record = record_legacy_promotion(
            plan_id=plan_id,
            variant_id=str(variant_id),
            variant_row=variant,
            actor=actor,
            selected=selected,
            rows=rows,
            requested_limit=requested_limit,
            charge_cash=charge_cash,
            per_delivery_cost=per_delivery_cost,
            budget_cash=budget,
            response_correlation=response_corr,
            visibility_level=str(visibility_level or "NORMAL"),
            shortfall_reason=shortfall_reason,
            now=now_dt,
            event_store=store,
        )
        receipts = nd_db.list_receipts(plan_id=plan_id, step_id=LEGACY_PROMOTE_STEP)
        outcome = {
            "delivered": len(events),
            "events": events,
            "plan_id": plan_id,
            "step_id": LEGACY_PROMOTE_STEP,
            "correlation_id": response_corr,
            "charge_cash": float(charge_cash),
            "per_delivery_cost": float(per_delivery_cost),
            "budget_cash": budget,
            "requested_limit": requested_limit,
            "selected": selected,
            "receipts": receipts,
            "reaction_events": [],
            "replayed": False,
            "status": record.get("status"),
            "timings": record.get("timings") or {},
        }
        if commit_hook is not None:
            commit_hook(outcome)

    effective_reactor = reactor or _default_reactor(news_service, store)
    outcome["reaction_events"] = run_promotion_reactions(
        plan_id=plan_id, reactor=effective_reactor, now=now_dt, event_store=store
    )
    return outcome


__all__ = [
    "LEGACY_BROADCAST_ENDPOINT",
    "LEGACY_BROADCAST_STEP",
    "LEGACY_PLAN_PREFIX",
    "LEGACY_PROMOTE_ENDPOINT",
    "LEGACY_PROMOTE_STEP",
    "PROMOTION_REASON",
    "SOCIAL_REASON",
    "converge_broadcast_reaction",
    "converge_promotion_reactions",
    "event_by_id",
    "find_delivered_event_by_delivery_id",
    "is_legacy_plan_id",
    "legacy_broadcast_plan_id",
    "legacy_promotion_plan_id",
    "legacy_reactor",
    "paid_promote_variant",
    "record_legacy_broadcast",
    "record_legacy_promotion",
    "run_broadcast_reaction",
    "run_promotion_reactions",
]
