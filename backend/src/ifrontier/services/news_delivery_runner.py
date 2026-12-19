"""Recipient selection, step execution and plan advancement for news delivery.

Split from ``news_delivery.py`` so each file stays reviewable: the authored
plan format, conditions and registration live in ``news_delivery_spec.py``;
the read-side observer views live in ``news_delivery.py``; this module owns
candidate selection, actual deliveries/broadcasts and idempotent retries.
"""
from __future__ import annotations

import random
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from ifrontier.core.logger import get_logger
from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_delivery as nd_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services import scenario_rules
from ifrontier.services import news_time
from ifrontier.services.news import NewsService
from ifrontier.services.news_delivery_spec import (
    CHANNEL_BROADCAST,
    CHANNEL_PRIVATE,
    CHANNEL_PROMOTION,
    CHANNELS,
    PLAN_EVENT,
    REACTION_EVENT,
    STEP_EVENT,
    SUCCESS_STEP_STATUSES,
    VERSION_FAILURE,
    VERSION_FIRST,
    VERSION_SUCCESS,
    VERSIONS,
    NewsDeliveryConflictError,
    NewsDeliveryError,
    NewsDeliveryNotFoundError,
    NewsDeliveryValidationError,
    _accepts_now,
    _append_event,
    _atomic,
    _bot_reaction_count,
    _broadcast_events,
    _event_exists,
    _event_id,
    _event_type_row,
    _find_delivered_event,
    _iso,
    _matched_conditions,
    _now_kwargs,
    _parse_stored,
    _resolve_now,
    _stored_event_to_envelope,
    _uuid,
    broadcast_correlation_id,
    delivery_correlation_id,
    ensure_embedded_plans,
    legacy_delivery_suppressed,
)

_log = get_logger(__name__)

# --- Recipient selection / delivery -------------------------------------------


def _user_ids() -> list[str]:
    try:
        return [str(u) for u in news_db.list_all_users(limit=5000) if u]
    except Exception:
        return []


def _ordinary_users(users: Sequence[str]) -> list[str]:
    return [
        u for u in users
        if not str(u).lower().startswith(("bot:", "system"))
    ]


def _source_candidates(
    source: Mapping[str, Any],
    *,
    users: Sequence[str],
    user_set: set[str],
    actor_exclude: set[str],
    rng: random.Random,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(eligible, rejected)`` candidate entries for one source."""
    kind = str(source.get("source") or "")
    eligible: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    def _add(user_id: Any, *, reason: str, extra: Mapping[str, Any] | None = None) -> None:
        uid = str(user_id or "").strip()
        if not uid:
            return
        entry = {"user_id": uid, "source": kind, "reason": reason}
        if extra:
            entry.update(extra)
        if uid in actor_exclude:
            rejected.append({**entry, "rejected_reason": "EXCLUDED"})
        elif uid not in user_set:
            rejected.append({**entry, "rejected_reason": "UNKNOWN_USER"})
        else:
            eligible.append(entry)

    if kind == "users":
        for uid in source.get("ids") or []:
            _add(uid, reason="EXPLICIT_OBSERVER")
    elif kind == "followers_of":
        actor = str(source.get("actor_id") or "")
        try:
            followers = news_db.list_followers(followee_id=actor, limit=5000)
        except Exception:
            followers = []
        if not followers:
            rejected.append({"source": kind, "actor_id": actor, "rejected_reason": "NO_RELATION_MATCH"})
        for uid in followers:
            _add(uid, reason="RELATION_FOLLOWS", extra={"relation_to": actor})
    elif kind == "followees_of":
        actor = str(source.get("actor_id") or "")
        try:
            followees = news_db.list_following(follower_id=actor, limit=5000)
        except Exception:
            followees = []
        if not followees:
            rejected.append({"source": kind, "actor_id": actor, "rejected_reason": "NO_RELATION_MATCH"})
        for uid in followees:
            _add(uid, reason="RELATION_FOLLOWS", extra={"relation_to": actor})
    elif kind == "holders_of_symbol":
        symbol = str(source.get("symbol") or "").upper()
        try:
            rows = get_connection().execute(
                "SELECT account_id, quantity FROM positions WHERE symbol = ? "
                "AND quantity > 0 ORDER BY account_id ASC",
                (symbol,),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
        if not rows:
            rejected.append({"source": kind, "symbol": symbol, "rejected_reason": "NO_COMPANY_HOLDER"})
        for row in rows:
            account_id = str(row["account_id"] or "")
            if account_id in user_set:
                _add(account_id, reason="COMPANY_AFFILIATION_HOLDER", extra={"symbol": symbol})
            else:
                rejected.append(
                    {
                        "user_id": account_id, "source": kind,
                        "reason": "COMPANY_AFFILIATION_HOLDER",
                        "rejected_reason": "NOT_A_NEWS_USER", "symbol": symbol,
                    }
                )
    elif kind == "card_owners":
        card_id = str(source.get("card_id") or "")
        try:
            rows = get_connection().execute(
                "SELECT user_id FROM news_ownership WHERE card_id = ? ORDER BY user_id ASC",
                (card_id,),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []
        owners = [str(row["user_id"] or "") for row in rows]
        if not owners:
            try:
                single = news_db.get_card_owner(card_id)
            except Exception:
                single = None
            if single:
                owners = [str(single)]
        if not owners:
            rejected.append({"source": kind, "card_id": card_id, "rejected_reason": "NO_CARD_OWNER"})
        for uid in owners:
            _add(uid, reason="CARD_OWNERSHIP", extra={"card_id": card_id})
    elif kind == "any_user":
        pool = _ordinary_users(users)
        rng.shuffle(pool)
        for uid in pool:
            _add(uid, reason="LIFE_POSITION")
    return eligible, rejected


def _select_recipients(
    plan_id: str,
    step: Mapping[str, Any],
    *,
    variant_id: str,
    now: datetime,
) -> dict[str, Any]:
    targets = step["targets"] or {}
    quota = int(targets.get("quota") or 1)
    seed = targets.get("seed", "")
    rng = random.Random(f"{plan_id}:{step['step_id']}:{variant_id}:{seed}")
    users = _user_ids()
    user_set = set(users)
    excluded = set(targets.get("exclude") or []) | {str(step.get("from_actor_id") or "system")}
    source_reports: list[dict[str, Any]] = []
    eligible: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, source in enumerate(targets.get("candidates") or []):
        found, rejected = _source_candidates(
            source, users=users, user_set=user_set, actor_exclude=excluded, rng=rng
        )
        added = 0
        for entry in found:
            uid = entry["user_id"]
            if uid in seen:
                continue
            seen.add(uid)
            eligible.append(entry)
            added += 1
        source_reports.append(
            {
                "index": idx,
                "source": source.get("source"),
                "eligible": added,
                "rejected": rejected[:10],
            }
        )
    selected = eligible[:quota]
    not_selected = [
        {**entry, "reason": "QUOTA_FULL"} for entry in eligible[quota : quota + 10]
    ]
    fallback_reports: list[dict[str, Any]] = []
    fallback_used = 0
    fallback_eligible: list[dict[str, Any]] = []
    if len(selected) < quota and targets.get("fallback"):
        for idx, source in enumerate(targets.get("fallback") or []):
            source_exclude = excluded | {entry["user_id"] for entry in selected} | seen
            found, rejected = _source_candidates(
                source, users=users, user_set=user_set, actor_exclude=source_exclude, rng=rng
            )
            added = 0
            for entry in found:
                uid = entry["user_id"]
                if uid in seen or uid in {e["user_id"] for e in selected}:
                    continue
                fallback_eligible.append({**entry, "fallback": True})
                added += 1
            fallback_reports.append(
                {
                    "index": idx,
                    "source": source.get("source"),
                    "eligible": added,
                    "rejected": rejected[:10],
                }
            )
        needed = quota - len(selected)
        fallback_used = min(needed, len(fallback_eligible))
        selected = selected + fallback_eligible[:needed]
    shortfall = max(0, quota - len(selected))
    if shortfall == 0:
        shortfall_reason = None
    elif not selected:
        shortfall_reason = "NO_QUALIFIED_OBSERVER"
    elif targets.get("fallback"):
        shortfall_reason = "FALLBACK_EXHAUSTED"
    else:
        shortfall_reason = "QUOTA_NOT_FILLED"
    return {
        "quota": quota,
        "sources": source_reports,
        "fallback_sources": fallback_reports,
        "selected": selected,
        "not_selected": not_selected,
        "fallback_used": fallback_used,
        "shortfall": shortfall,
        "shortfall_reason": shortfall_reason,
        "unfilled": len(selected) == 0,
        "seed": str(seed),
        "evaluated_at": _iso(now),
    }


# --- Step execution ------------------------------------------------------------


def _variant_rows(card_id: str) -> list[dict[str, Any]]:
    try:
        rows = get_connection().execute(
            "SELECT variant_id, text, author_id, parent_variant_id, mutation_depth, "
            "published_at, created_at FROM news WHERE card_id = ? "
            "AND variant_id IS NOT NULL ORDER BY rowid ASC",
            (str(card_id),),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(row) for row in rows]


def _resolve_variant(card_id: str, version_role: str) -> tuple[str | None, str]:
    """Return ``(variant_id, state)`` where state is success/failure/first/pending."""
    rows = _variant_rows(card_id)
    state = "pending"
    try:
        scenario_state = news_db.get_scenario_state(str(card_id)) or {}
        outcome = str(scenario_state.get("scenario_outcome") or "").upper()
        if outcome == "SUCCESS":
            state = "success"
        elif outcome == "FAILURE":
            state = "failure"
        elif outcome == "SUPPRESSED":
            state = "suppressed"
    except Exception:
        outcome = ""
    if version_role == VERSION_SUCCESS:
        vid = scenario_rules.scenario_success_variant_id(str(card_id))
        if vid:
            return vid, "success"
        # Non-scenario material card: its first runtime version plays the role.
        if rows and not outcome:
            return str(rows[0]["variant_id"]), "success"
        return None, state
    if version_role == VERSION_FAILURE:
        vid = scenario_rules.scenario_failure_variant_id(str(card_id))
        return vid, state
    if rows:
        return str(rows[0]["variant_id"]), state
    return None, state


def _variant_produced_at(variant_id: str) -> datetime | None:
    try:
        row = news_db.get_variant(str(variant_id))
    except Exception:
        row = None
    if not row:
        return None
    return _parse_stored(row.get("published_at")) or _parse_stored(row.get("created_at"))


def _delivery_reason_for(step: Mapping[str, Any]) -> str:
    if step.get("delivery_reason"):
        return str(step["delivery_reason"])
    return f"INTELLIGENCE:{step['step_id']}"


def deliver_targeted_recipient(
    *,
    plan_id: str,
    step_id: str,
    channel: str,
    variant_id: str,
    user_id: str,
    from_actor: str,
    visibility: str,
    reason: str,
    correlation_id: Any | None = None,
    selection_source: str = "",
    produced_at: datetime | None = None,
    effective_delay_seconds: int = 0,
    news_service: NewsService,
    now: datetime,
) -> dict[str, Any]:
    """Deliver one exact version to one observer and persist its unified receipt.

    Shared by the delivery-plan runner and the legacy promotion bridge.  The
    receipt is keyed deterministically by ``(plan_id, step_id, variant_id,
    user_id)`` so retries/restarts converge on the same actual delivery instead
    of writing another one.  Callers handle delivery/permission failures.
    """
    corr = correlation_id or delivery_correlation_id(plan_id, step_id, variant_id, user_id)
    existing_receipt = nd_db.get_receipt(plan_id, step_id, variant_id, user_id)
    plan_receipt = nd_db.find_plan_receipt(plan_id, variant_id, user_id)
    if existing_receipt is not None or plan_receipt is not None:
        prior = existing_receipt or plan_receipt
        return {
            "user_id": user_id,
            "prior_receipt": prior,
            "delivery_id": str(prior.get("delivery_id") or ""),
            "event": None,
            "reaction_event": _find_delivered_event(corr),
            "is_new": False,
            "already_delivered": True,
            "delivered_at": prior.get("delivered_at"),
            "effective_at": prior.get("effective_at"),
            "correlation_id": corr,
            "selection_source": selection_source,
        }
    try:
        variant = news_db.get_variant(str(variant_id))
    except Exception:
        variant = None
    if not variant or not variant.get("card_id"):
        raise ValueError("variant not found")
    card_id = str(variant.get("card_id") or "")
    if produced_at is None:
        produced_at = _variant_produced_at(str(variant_id))
    delivery_id, event = news_service.deliver_variant(
        variant_id=str(variant_id),
        to_player_id=str(user_id),
        from_actor_id=str(from_actor),
        visibility_level=str(visibility),
        delivery_reason=str(reason),
        correlation_id=corr,
        **_now_kwargs(news_service.deliver_variant, now),
    )
    existing_delivery = None
    if event is None:
        try:
            existing_delivery = news_db.find_delivery(
                variant_id=str(variant_id),
                to_player_id=str(user_id),
                from_actor_id=str(from_actor),
                delivery_reason=str(reason),
            )
        except Exception:
            existing_delivery = None
    delivered_dt = (
        _parse_stored(event.occurred_at) if event is not None else None
    ) or _parse_stored((existing_delivery or {}).get("delivered_at")) or now
    effective_dt = delivered_dt + timedelta(seconds=int(effective_delay_seconds or 0))
    nd_db.insert_receipt(
        receipt_id=str(_uuid("receipt", plan_id, step_id, variant_id, user_id)),
        plan_id=plan_id,
        step_id=step_id,
        card_id=card_id,
        variant_id=str(variant_id),
        user_id=str(user_id),
        delivery_id=str(delivery_id or (existing_delivery or {}).get("delivery_id") or ""),
        channel=channel,
        delivery_reason=str(reason),
        visibility_level=str(visibility),
        selection_source=selection_source,
        is_new=event is not None,
        produced_at=_iso(produced_at) if produced_at else None,
        delivered_at=_iso(delivered_dt),
        effective_at=_iso(effective_dt),
        now=_iso(now),
    )
    if event is not None:
        # Best-effort first-receipt notification for downstream time work
        # (e.g. viral-flow natural-forward opportunities).  Failures are
        # isolated inside the hook dispatcher and never undo the delivery.
        news_time.notify_delivery_hooks(
            delivery_event=event,
            receipt={
                "delivery_id": str(delivery_id or ""),
                "variant_id": str(variant_id),
                "card_id": card_id,
                "user_id": str(user_id),
                "channel": channel,
                "delivery_reason": str(reason),
                "delivered_at": _iso(delivered_dt),
                "effective_at": _iso(effective_dt),
                "plan_id": plan_id,
                "step_id": step_id,
            },
            now=now,
        )
    reaction_event = event
    if reaction_event is None:
        reaction_event = _find_delivered_event(corr)
    return {
        "user_id": user_id,
        "prior_receipt": None,
        "delivery_id": str(delivery_id or (existing_delivery or {}).get("delivery_id") or ""),
        "event": event,
        "reaction_event": reaction_event,
        "is_new": event is not None,
        "already_delivered": event is None,
        "delivered_at": _iso(delivered_dt),
        "effective_at": _iso(effective_dt),
        "correlation_id": corr,
        "selection_source": selection_source,
    }


def react_once(
    *,
    plan_id: str,
    step_id: str,
    variant_id: str,
    target: str,
    correlation_id: UUID | None,
    event: EventEnvelopeJson | None,
    kind: str,
    reactor: Callable[..., Any] | None,
    now: datetime,
    event_store: SqliteEventStore,
) -> list[EventEnvelopeJson]:
    """Invoke the bot reaction callback at most once for one delivery/broadcast."""
    if reactor is None or event is None:
        return []
    marker_id = _event_id("reaction", plan_id, step_id, variant_id, target)
    if _event_exists(marker_id):
        return []
    if _bot_reaction_count(correlation_id) > 0:
        _append_marker(
            event_store,
            event_id=marker_id,
            event_type=REACTION_EVENT,
            occurred_at=now,
            payload={
                "plan_id": plan_id, "step_id": step_id, "variant_id": variant_id,
                "target": target, "kind": kind, "emitted": 0,
                "reason": "EXISTING_CORRELATION_REACTION",
            },
            correlation_id=correlation_id,
        )
        return []
    try:
        if kind == "broadcast":
            emitted = list(reactor(broadcast_event=event) or [])
        else:
            emitted = list(reactor(delivery_event=event) or [])
    except Exception:
        _log.exception("News delivery reaction failed for %s/%s", plan_id, step_id)
        return []
    _append_marker(
        event_store,
        event_id=marker_id,
        event_type=REACTION_EVENT,
        occurred_at=now,
        payload={
            "plan_id": plan_id, "step_id": step_id, "variant_id": variant_id,
            "target": target, "kind": kind, "emitted": len(emitted),
        },
        correlation_id=correlation_id,
    )
    return emitted


def _append_marker(
    event_store: SqliteEventStore,
    *,
    event_id: UUID,
    event_type: str,
    occurred_at: datetime,
    payload: dict[str, Any],
    correlation_id: UUID | None = None,
) -> None:
    if _event_exists(event_id):
        return
    _append_event(
        event_store,
        event_id=event_id,
        event_type=event_type,
        occurred_at=occurred_at,
        actor_id="system",
        payload=payload,
        correlation_id=correlation_id,
    )


def _step_event(
    event_store: SqliteEventStore,
    *,
    plan_id: str,
    step_id: str,
    status: str,
    decision: Mapping[str, Any],
    now: datetime,
    variant_id: str | None = None,
) -> EventEnvelopeJson | None:
    event_id = _event_id("step", plan_id, step_id, status, variant_id or "")
    if _event_exists(event_id):
        return None
    return _append_event(
        event_store,
        event_id=event_id,
        event_type=STEP_EVENT,
        occurred_at=now,
        actor_id="system",
        payload={
            "plan_id": plan_id,
            "step_id": step_id,
            "status": status,
            "variant_id": variant_id,
            "decision": dict(decision),
            "at": _iso(now),
        },
    )


def _execute_broadcast(
    *,
    plan: Mapping[str, Any],
    step: Mapping[str, Any],
    variant_id: str,
    produced_at: datetime | None,
    now: datetime,
    news_service: NewsService,
    event_store: SqliteEventStore,
    reactor: Callable[..., Any] | None,
) -> tuple[str, dict[str, Any], dict[str, Any], list[EventEnvelopeJson]]:
    plan_id = str(plan["plan_id"])
    step_id = str(step["step_id"])
    corr = broadcast_correlation_id(plan_id, step_id, variant_id)
    channel = str(step.get("from_actor_id") or "system")
    visibility = str(step.get("visibility_level") or "NORMAL")
    kwargs = dict(
        variant_id=variant_id,
        channel="GLOBAL_MANDATORY",
        visibility_level=visibility,
        actor_id=channel,
        limit_users=5000,
        correlation_id=corr,
    )
    if hasattr(news_service, "broadcast_variant_once"):
        delivered, event, replayed = news_service.broadcast_variant_once(
            **kwargs, **_now_kwargs(news_service.broadcast_variant_once, now)
        )
    else:
        delivered, event = news_service.broadcast_variant(
            **kwargs, **_now_kwargs(news_service.broadcast_variant, now)
        )
        replayed = False
    events: list[EventEnvelopeJson] = []
    broadcast_dt = now
    if event is not None:
        parsed = _parse_stored(event.occurred_at)
        if parsed is not None:
            broadcast_dt = parsed
    effective_dt = broadcast_dt + timedelta(seconds=int(step.get("effective_delay_seconds") or 0))
    # Action eligibility starts at max(actual delivery, effective_at).
    reaction_base = max(now, effective_dt)
    # timed mode: the exposure only enqueues delayed per-cohort judgments; the
    # react_once marker then means "queued" and never blocks the due handler.
    timed = news_time.is_timed_mode()
    exposure_reactor = (
        news_time.enqueue_reactor(reactor, now=reaction_base) if timed else reactor
    )
    emitted = react_once(
        plan_id=plan_id,
        step_id=step_id,
        variant_id=variant_id,
        target="__broadcast__",
        correlation_id=corr,
        event=event,
        kind="broadcast",
        reactor=exposure_reactor,
        now=now,
        event_store=event_store,
    )
    if event is not None and not replayed:
        news_time.notify_broadcast_hooks(
            broadcast_event=event,
            delivered_count=int(delivered or 0),
            now=now,
        )
    events.extend(emitted)
    timings = {
        "produced_at": _iso(produced_at) if produced_at else None,
        "delivered_at": _iso(broadcast_dt),
        "effective_at": _iso(effective_dt),
        "published_at": _iso(broadcast_dt),
    }
    decision = {
        "channel": CHANNEL_BROADCAST,
        "broadcast_correlation_id": str(corr),
        "delivered_count": int(delivered or 0),
        "replayed": bool(replayed),
        "broadcast_event_id": str(event.event_id) if event is not None else None,
    }
    return "DELIVERED", decision, timings, events


def _execute_targeted(
    *,
    plan: Mapping[str, Any],
    step: Mapping[str, Any],
    variant_id: str,
    produced_at: datetime | None,
    now: datetime,
    news_service: NewsService,
    event_store: SqliteEventStore,
    reactor: Callable[..., Any] | None,
) -> tuple[str, dict[str, Any], dict[str, Any], list[EventEnvelopeJson]]:
    plan_id = str(plan["plan_id"])
    step_id = str(step["step_id"])
    selection = _select_recipients(plan_id, step, variant_id=variant_id, now=now)
    channel = str(step["channel"])
    from_actor = str(step.get("from_actor_id") or "system")
    visibility = str(step.get("visibility_level") or ("PRIVATE" if channel == CHANNEL_PRIVATE else "NORMAL"))
    reason = _delivery_reason_for(step)
    effective_delay = int(step.get("effective_delay_seconds") or 0)
    timed = news_time.is_timed_mode()
    recipient_rows: list[dict[str, Any]] = []
    fresh_events: list[EventEnvelopeJson] = []
    reaction_events: list[EventEnvelopeJson] = []
    for entry in selection["selected"]:
        user_id = str(entry["user_id"])
        corr = delivery_correlation_id(plan_id, step_id, variant_id, user_id)
        try:
            outcome = deliver_targeted_recipient(
                plan_id=plan_id,
                step_id=step_id,
                channel=channel,
                variant_id=variant_id,
                user_id=user_id,
                from_actor=from_actor,
                visibility=visibility,
                reason=reason,
                correlation_id=corr,
                selection_source=str(entry.get("source") or ""),
                produced_at=produced_at,
                effective_delay_seconds=effective_delay,
                news_service=news_service,
                now=now,
            )
        except Exception:
            _log.exception("News delivery failed for %s/%s -> %s", plan_id, step_id, user_id)
            recipient_rows.append({**entry, "delivery_id": "", "error": "DELIVERY_FAILED", "is_new": False})
            continue
        prior = outcome.get("prior_receipt")
        if prior is not None:
            recipient_rows.append(
                {
                    **entry,
                    "delivery_id": prior.get("delivery_id") or "",
                    "already_delivered": True,
                    "is_new": False,
                }
            )
        else:
            if outcome["event"] is not None:
                fresh_events.append(outcome["event"])
            recipient_rows.append(
                {
                    **entry,
                    "delivery_id": outcome["delivery_id"],
                    "delivered_at": outcome["delivered_at"],
                    "effective_at": outcome["effective_at"],
                    "already_delivered": not outcome["is_new"],
                    "is_new": outcome["is_new"],
                }
            )
        # One reaction per delivered/broadcast exposure.  When a receipt was
        # written by a crashed attempt, the stored delivery event still drives
        # the same once-only convergence path.
        reaction_event = outcome.get("reaction_event")
        if reaction_event is not None:
            # Action eligibility starts at max(actual delivery, effective_at);
            # in timed mode the delayed reaction is based on that instant.
            base_dt = now
            effective_dt = _parse_stored(outcome.get("effective_at"))
            if effective_dt is not None and effective_dt > base_dt:
                base_dt = effective_dt
            exposure_reactor = (
                news_time.enqueue_reactor(reactor, now=base_dt) if timed else reactor
            )
            reaction_events.extend(
                react_once(
                    plan_id=plan_id,
                    step_id=step_id,
                    variant_id=variant_id,
                    target=user_id,
                    correlation_id=corr,
                    event=reaction_event,
                    kind="delivery",
                    reactor=exposure_reactor,
                    now=now,
                    event_store=event_store,
                )
            )
    receipts = [row for row in recipient_rows if not row.get("error")]
    delivered_rows = [row for row in recipient_rows if row.get("delivery_id")]
    delivered_count = len(delivered_rows)
    quota = int(selection["quota"])
    if delivered_count == 0:
        status = "UNFILLED"
    elif delivered_count < quota:
        status = "PARTIAL"
    else:
        status = "DELIVERED"
    shortfall = max(0, quota - delivered_count)
    if delivered_count == 0 and selection["shortfall_reason"] is None:
        selection["shortfall_reason"] = "NO_QUALIFIED_OBSERVER"
    delivered_times = [
        _parse_stored(row.get("delivered_at")) for row in delivered_rows
    ]
    delivered_times = [dt for dt in delivered_times if dt is not None]
    effective_times = [
        _parse_stored(row.get("effective_at")) for row in delivered_rows
    ]
    effective_times = [dt for dt in effective_times if dt is not None]
    timings = {
        "produced_at": _iso(produced_at) if produced_at else None,
        "delivered_at": _iso(min(delivered_times)) if delivered_times else None,
        "effective_at": _iso(min(effective_times)) if effective_times else None,
        "published_at": None,
    }
    decision = {
        "channel": channel,
        "selection": selection,
        "recipients": recipient_rows,
        "delivered_count": delivered_count,
        "shortfall": shortfall,
        "shortfall_reason": selection.get("shortfall_reason"),
        "delivery_reason": reason,
        "effective_delay_seconds": effective_delay,
    }
    return status, decision, timings, fresh_events + reaction_events


def _note_pending(
    plan_id: str,
    step_id: str,
    *,
    reason: str,
    now: datetime,
    extra: Mapping[str, Any] | None = None,
) -> None:
    """Store a lightweight waiting reason without emitting a progress event."""
    try:
        current = nd_db.get_step(plan_id, step_id)
        if current is None or current["status"] != "PENDING":
            return
        decision = {"status": "PENDING", "reason": reason, "evaluated_at": _iso(now)}
        if extra:
            decision.update(extra)
        if current.get("decision") == decision:
            return
        nd_db.update_step(
            plan_id, step_id, status="PENDING", decision=decision, reason=reason, now=_iso(now)
        )
    except Exception:
        return


def _advance_plan(
    plan_row: Mapping[str, Any],
    *,
    now: datetime,
    event_store: SqliteEventStore,
    news_service: NewsService,
    reactor: Callable[..., Any] | None,
) -> dict[str, Any]:
    plan = plan_row["plan"]
    plan_id = str(plan_row["plan_id"])
    steps_cfg = list(plan.get("steps") or [])
    steps_state = {str(s["step_id"]): s for s in nd_db.list_steps(plan_id)}
    result: dict[str, Any] = {
        "plan_id": plan_id,
        "delivered": [],
        "suppressed": [],
        "unfilled": [],
        "aborted": [],
        "events": [],
    }
    if all(str(s["status"]) in nd_db.TERMINAL_STEP_STATUSES for s in steps_state.values()) and steps_state:
        return result

    t0 = _parse_stored(plan_row.get("t0")) or now

    # Plan-level abort takes precedence over every pending step.
    if plan_row.get("abort_if"):
        triggers = _matched_conditions(plan_row["abort_if"], now=now)
        if triggers:
            for step in steps_cfg:
                state = steps_state.get(str(step["step_id"]))
                if state is None or state["status"] in nd_db.TERMINAL_STEP_STATUSES:
                    continue
                decision = {
                    "reason": "PLAN_ABORTED_BY_CONDITION",
                    "matched": triggers,
                    "evaluated_at": _iso(now),
                }
                nd_db.update_step(
                    plan_id, str(step["step_id"]), status="ABORTED",
                    decision=decision, reason="PLAN_ABORTED_BY_CONDITION", now=_iso(now),
                )
                steps_state[str(step["step_id"])] = nd_db.get_step(plan_id, str(step["step_id"])) or {
                    **state, "status": "ABORTED", "decision": decision,
                }
                event = _step_event(
                    event_store, plan_id=plan_id, step_id=str(step["step_id"]),
                    status="ABORTED", decision=decision, now=now,
                )
                if event is not None:
                    result["events"].append(event.model_dump(mode="json"))
                result["aborted"].append(
                    {"plan_id": plan_id, "step_id": str(step["step_id"]), "reason": "PLAN_ABORTED_BY_CONDITION", "matched": triggers}
                )
            nd_db.update_plan_status(plan_id, "ABORTED", now=_iso(now))
            _append_marker(
                event_store,
                event_id=_event_id("plan", plan_id, "ABORTED"),
                event_type=PLAN_EVENT,
                occurred_at=now,
                payload={"plan_id": plan_id, "status": "ABORTED", "matched": triggers},
            )
            return result

    for step in steps_cfg:
        step_id = str(step["step_id"])
        state = nd_db.get_step(plan_id, step_id) or steps_state.get(step_id)
        if state is None or state["status"] in nd_db.TERMINAL_STEP_STATUSES:
            continue
        steps_state[step_id] = state
        # Step-level abort condition.
        step_abort = _matched_conditions(step.get("abort_if") or [], now=now)
        if step_abort:
            decision = {"reason": "STEP_ABORTED_BY_CONDITION", "matched": step_abort, "evaluated_at": _iso(now)}
            nd_db.update_step(
                plan_id, step_id, status="ABORTED", decision=decision,
                reason="STEP_ABORTED_BY_CONDITION", now=_iso(now),
            )
            event = _step_event(event_store, plan_id=plan_id, step_id=step_id, status="ABORTED", decision=decision, now=now)
            if event is not None:
                result["events"].append(event.model_dump(mode="json"))
            result["aborted"].append({"plan_id": plan_id, "step_id": step_id, "reason": "STEP_ABORTED_BY_CONDITION"})
            continue
        # Dependencies.
        dep_times: list[datetime] = []
        dep_blocked = None
        for dep in step.get("depends_on") or []:
            # Re-read dependencies so a step delivered earlier in this same
            # advance pass can satisfy a zero-delay dependent step.
            dep_state = nd_db.get_step(plan_id, str(dep)) or steps_state.get(str(dep))
            if dep_state is None or dep_state["status"] == "PENDING":
                dep_blocked = ("WAIT", "WAIT_DEPENDENCY")
                break
            if dep_state["status"] not in SUCCESS_STEP_STATUSES:
                dep_blocked = (
                    "SKIP", f"DEPENDENCY_{dep_state['status']}",
                )
                break
            dep_time = _parse_stored(dep_state.get("delivered_at")) or _parse_stored(dep_state.get("effective_at"))
            if dep_time is not None:
                dep_times.append(dep_time)
        if dep_blocked is not None:
            kind, reason = dep_blocked
            if kind == "WAIT":
                _note_pending(plan_id, step_id, reason=reason, now=now)
                continue
            decision = {"reason": reason, "evaluated_at": _iso(now)}
            nd_db.update_step(
                plan_id, step_id, status="SKIPPED", decision=decision, reason=reason, now=_iso(now)
            )
            event = _step_event(event_store, plan_id=plan_id, step_id=step_id, status="SKIPPED", decision=decision, now=now)
            if event is not None:
                result["events"].append(event.model_dump(mode="json"))
            continue
        # Due time: relative to t0, or to the last dependency completion.
        delay = int(step.get("delay_seconds") or 0)
        if dep_times:
            base = max(dep_times)
        elif plan.get("t0_explicit"):
            base = t0
        else:
            # Authored plans without an explicit t0 anchor a step to its target
            # card's resolved schedule (the owner schedule if the card has none).
            target_card = news_db.get_main_card(str(step["card_id"]))
            target_scheduled = (
                _parse_stored(getattr(target_card, "scheduled_at", None))
                if target_card is not None
                else None
            )
            base = target_scheduled or t0
        due = base + timedelta(seconds=delay)
        if now < due:
            _note_pending(plan_id, step_id, reason="NOT_DUE", now=now, extra={"due_at": _iso(due)})
            continue
        variant_id, variant_state = _resolve_variant(str(step["card_id"]), str(step["version"]))
        if not variant_id:
            # A success step whose target card terminally failed (or a failure
            # step whose card succeeded) can never get a version: skip it.
            if step["version"] == VERSION_SUCCESS and variant_state in {"failure", "suppressed"}:
                decision = {"reason": "TARGET_CARD_DID_NOT_SUCCEED", "evaluated_at": _iso(now)}
                nd_db.update_step(
                    plan_id, step_id, status="SKIPPED", decision=decision,
                    reason="TARGET_CARD_DID_NOT_SUCCEED", now=_iso(now),
                )
                event = _step_event(event_store, plan_id=plan_id, step_id=step_id, status="SKIPPED", decision=decision, now=now)
                if event is not None:
                    result["events"].append(event.model_dump(mode="json"))
                continue
            if step["version"] == VERSION_FAILURE and variant_state == "success":
                decision = {"reason": "TARGET_CARD_DID_NOT_FAIL", "evaluated_at": _iso(now)}
                nd_db.update_step(
                    plan_id, step_id, status="SKIPPED", decision=decision,
                    reason="TARGET_CARD_DID_NOT_FAIL", now=_iso(now),
                )
                event = _step_event(event_store, plan_id=plan_id, step_id=step_id, status="SKIPPED", decision=decision, now=now)
                if event is not None:
                    result["events"].append(event.model_dump(mode="json"))
                continue
            if step["version"] == VERSION_FAILURE and variant_state in {"failure", "suppressed"}:
                # The card failed/suppressed without an authored alternative
                # report; a failure step has nothing to deliver.
                decision = {"reason": "FAILURE_VERSION_NOT_EMITTED", "evaluated_at": _iso(now)}
                nd_db.update_step(
                    plan_id, step_id, status="SKIPPED", decision=decision,
                    reason="FAILURE_VERSION_NOT_EMITTED", now=_iso(now),
                )
                event = _step_event(event_store, plan_id=plan_id, step_id=step_id, status="SKIPPED", decision=decision, now=now)
                if event is not None:
                    result["events"].append(event.model_dump(mode="json"))
                continue
            if variant_state in {"success", "failure", "suppressed"}:
                # Terminal decision but no matching runtime version exists.
                decision = {"reason": "VERSION_NOT_EMITTED", "evaluated_at": _iso(now)}
                nd_db.update_step(
                    plan_id, step_id, status="SKIPPED", decision=decision,
                    reason="VERSION_NOT_EMITTED", now=_iso(now),
                )
                event = _step_event(event_store, plan_id=plan_id, step_id=step_id, status="SKIPPED", decision=decision, now=now)
                if event is not None:
                    result["events"].append(event.model_dump(mode="json"))
                continue
            _note_pending(plan_id, step_id, reason="VERSION_NOT_AVAILABLE", now=now)
            continue
        produced_at = _variant_produced_at(variant_id)
        suppress = _matched_conditions(step.get("suppress_if") or [], now=now)
        if suppress:
            decision = {"reason": "SUPPRESSED_BY_CONDITION", "matched": suppress, "evaluated_at": _iso(now)}
            timings = {
                "produced_at": _iso(produced_at) if produced_at else None,
                "delivered_at": None, "effective_at": None, "published_at": None,
            }
            nd_db.update_step(
                plan_id, step_id, status="SUPPRESSED", decision=decision,
                variant_id=variant_id, produced_at=timings["produced_at"],
                reason="SUPPRESSED_BY_CONDITION", now=_iso(now),
            )
            event = _step_event(event_store, plan_id=plan_id, step_id=step_id, status="SUPPRESSED", decision=decision, now=now, variant_id=variant_id)
            if event is not None:
                result["events"].append(event.model_dump(mode="json"))
            result["suppressed"].append({"plan_id": plan_id, "step_id": step_id, "reason": "SUPPRESSED_BY_CONDITION", "matched": suppress})
            continue
        try:
            if step["channel"] == CHANNEL_BROADCAST:
                status, decision, timings, events = _execute_broadcast(
                    plan=plan_row, step=step, variant_id=variant_id,
                    produced_at=produced_at, now=now, news_service=news_service,
                    event_store=event_store, reactor=reactor,
                )
            else:
                status, decision, timings, events = _execute_targeted(
                    plan=plan_row, step=step, variant_id=variant_id,
                    produced_at=produced_at, now=now, news_service=news_service,
                    event_store=event_store, reactor=reactor,
                )
        except Exception as exc:
            _log.exception("News delivery step %s/%s failed", plan_id, step_id)
            decision = {"status": "ERROR", "error": str(exc), "evaluated_at": _iso(now)}
            nd_db.update_step(
                plan_id, step_id, status="ERROR", decision=decision,
                variant_id=variant_id, reason="STEP_ERROR", now=_iso(now),
            )
            event = _step_event(event_store, plan_id=plan_id, step_id=step_id, status="ERROR", decision=decision, now=now, variant_id=variant_id)
            if event is not None:
                result["events"].append(event.model_dump(mode="json"))
            continue
        delivered_count = int(decision.get("delivered_count") or 0)
        shortfall = int(decision.get("shortfall") or 0)
        reason = decision.get("shortfall_reason") if status in {"UNFILLED", "PARTIAL"} else None
        nd_db.update_step(
            plan_id, step_id, status=status, decision=decision,
            produced_at=timings.get("produced_at"),
            delivered_at=timings.get("delivered_at"),
            effective_at=timings.get("effective_at"),
            published_at=timings.get("published_at"),
            variant_id=variant_id,
            delivered_count=delivered_count,
            shortfall=shortfall,
            reason=reason,
            now=_iso(now),
        )
        for event in events:
            result["events"].append(event.model_dump(mode="json"))
        event = _step_event(event_store, plan_id=plan_id, step_id=step_id, status=status, decision=decision, now=now, variant_id=variant_id)
        if event is not None:
            result["events"].append(event.model_dump(mode="json"))
        item = {
            "plan_id": plan_id,
            "step_id": step_id,
            "status": status,
            "variant_id": variant_id,
            "delivered_count": delivered_count,
            "shortfall": shortfall,
            "shortfall_reason": reason,
            "timings": timings,
        }
        if status == "UNFILLED":
            result["unfilled"].append({**item, "reason": reason})
        elif status in {"DELIVERED", "PARTIAL"}:
            result["delivered"].append(item)
    # Refresh plan status when every step is terminal.
    all_steps = [nd_db.get_step(plan_id, str(step["step_id"])) for step in steps_cfg]
    all_steps = [state for state in all_steps if state is not None]
    if all_steps and all(str(s["status"]) in nd_db.TERMINAL_STEP_STATUSES for s in all_steps):
        statuses = {str(s["status"]) for s in all_steps}
        plan_status = "COMPLETED" if statuses == {"DELIVERED"} else "PARTIAL"
        if str(plan_row.get("status") or "ACTIVE") != plan_status:
            nd_db.update_plan_status(plan_id, plan_status, now=_iso(now))
            _append_marker(
                event_store,
                event_id=_event_id("plan", plan_id, plan_status),
                event_type=PLAN_EVENT,
                occurred_at=now,
                payload={"plan_id": plan_id, "status": plan_status},
            )
    return result


def advance_deliveries(
    *,
    now: datetime | str | None = None,
    event_store: SqliteEventStore | None = None,
    news_service: NewsService | None = None,
    reactor: Callable[..., Any] | None = None,
    plan_ids: Sequence[str] | None = None,
    register_embedded: bool = True,
) -> dict[str, Any]:
    """Advance all active delivery plans idempotently.

    Safe to call on every tick (or repeatedly for the same ``now``): terminal
    steps are skipped, existing receipts/broadcasts/reactions are detected and
    no duplicate delivery, broadcast or bot reaction is produced.
    """
    now_dt = _resolve_now(now)
    event_store = event_store or SqliteEventStore()
    news_service = news_service or NewsService(event_store)
    nd_db.ensure_schema()
    if register_embedded:
        try:
            ensure_embedded_plans()
        except Exception:
            _log.exception("Embedded delivery plan registration failed")
    wanted = set(str(p) for p in plan_ids) if plan_ids is not None else None
    summary: dict[str, Any] = {
        "now": _iso(now_dt),
        "plans": [],
        "delivered": [],
        "suppressed": [],
        "unfilled": [],
        "aborted": [],
        "events": [],
    }
    for plan_row in nd_db.list_plans():
        plan_id = str(plan_row["plan_id"])
        if plan_id.startswith("legacy:"):
            # Legacy /news/propagate and /news/broadcast records use the same
            # plan/step/receipt tables for observation and crash convergence,
            # but they are executed synchronously by their route and must never
            # be advanced (or treated as authored scenario steps) by the tick.
            continue
        if wanted is not None and plan_id not in wanted:
            continue
        try:
            outcome = _advance_plan(
                plan_row, now=now_dt, event_store=event_store,
                news_service=news_service, reactor=reactor,
            )
        except Exception:
            _log.exception("Delivery plan %s advancement failed", plan_id)
            continue
        summary["delivered"].extend(outcome["delivered"])
        summary["suppressed"].extend(outcome["suppressed"])
        summary["unfilled"].extend(outcome["unfilled"])
        summary["aborted"].extend(outcome["aborted"])
        summary["events"].extend(outcome["events"])
        current = nd_db.get_plan(plan_id) or {}
        summary["plans"].append(
            {
                "plan_id": plan_id,
                "status": current.get("status"),
                "delivered": len(outcome["delivered"]),
                "suppressed": len(outcome["suppressed"]),
                "unfilled": len(outcome["unfilled"]),
                "aborted": len(outcome["aborted"]),
            }
        )
    return summary
