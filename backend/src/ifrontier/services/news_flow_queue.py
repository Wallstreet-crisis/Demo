"""M2-A queue/suppression/reaction adapters (time-core is the only scheduler).

Owns enqueue calls into time-core for natural-forward decisions and edge
deliveries, the M3 suppression pre-send hook, first-receipt reaction scheduling
through the existing market-bots runner, and pending-row reconciliation against
terminal time-core tasks.  No content/target logic lives here.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Mapping, Optional
from uuid import NAMESPACE_URL, uuid5

from ifrontier.infra.sqlite import news_flow as flow_db
from ifrontier.infra.sqlite.db import transaction
from ifrontier.services import news_time
from ifrontier.services.news_evidence_primitives import normalize_identity

from ifrontier.services.news_flow_stats import (
    KIND_DELIVER,
    KIND_FORWARD,
    NewsFlowError,
    _iso,
    _now,
    _parse_dt,
    _room_id,
    forward_edge_dedupe_key,
)

_LOG = logging.getLogger(__name__)


def _task_correlation(seed: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"ifrontier:news-flow:{_room_id()}:{seed}"))


def _enqueue_forward_task(opportunity: Mapping[str, Any], *, now: datetime) -> Optional[Dict[str, Any]]:
    try:
        task, _created = news_time.enqueue_task(
            kind=KIND_FORWARD,
            dedupe_key=str(opportunity["dedupe_key"]),
            payload={
                "opportunity_id": str(opportunity["opportunity_id"]),
                "variant_id": str(opportunity["variant_id"]),
                "root_variant_id": str(opportunity["root_variant_id"]),
                "source_group": str(opportunity["source_group"]),
                "to_user": str(opportunity["to_user"]),
                "first_delivery_id": opportunity.get("first_delivery_id"),
                "first_delivered_at": str(opportunity["first_delivered_at"]),
                "root_published_at": str(opportunity["root_published_at"]),
                "natural_window_end": str(opportunity["natural_window_end"]),
                "decision_due_at": str(opportunity["decision_due_at"]),
                "decision_delay_seconds": int(opportunity.get("decision_delay_seconds") or 0),
                "seed": str(opportunity.get("seed") or ""),
                "roll": opportunity.get("roll"),
                "willing": opportunity.get("willing"),
            },
            due_at=str(opportunity["decision_due_at"]),
            expires_at=str(opportunity["natural_window_end"]),
            variant_id=str(opportunity["variant_id"]),
            card_id=str(opportunity["source_group"]),
            source_group=str(opportunity["source_group"]),
            actor_id=str(opportunity["to_user"]),
            target_id=None,
            correlation_id=_task_correlation(str(opportunity["opportunity_id"])),
            now=now,
        )
        return task
    except (ImportError, AttributeError):
        return None


def _enqueue_deliver_task(edge: Mapping[str, Any], *, now: datetime) -> Optional[Dict[str, Any]]:
    try:
        task, _created = news_time.enqueue_task(
            kind=KIND_DELIVER,
            dedupe_key=forward_edge_dedupe_key(str(edge["edge_id"])),
            payload={
                "edge_id": str(edge["edge_id"]),
                "variant_id": str(edge["variant_id"]),
                "root_variant_id": str(edge["root_variant_id"]),
                "source_group": str(edge["source_group"]),
                "to_user": str(edge["to_user"]),
                "from_user": str(edge["from_user"]),
                "channel": str(edge["channel"]),
                "sent_at": str(edge["sent_at"]),
                "planned_delivered_at": str(edge["planned_delivered_at"]),
                "transfer_delay_seconds": int(edge.get("transfer_delay_seconds") or 0),
                "natural_window_end": str(edge["natural_window_end"]),
                "seed": str(edge.get("seed") or ""),
            },
            due_at=str(edge["planned_delivered_at"]),
            expires_at=None,
            variant_id=str(edge["variant_id"]),
            card_id=str(edge["source_group"]),
            source_group=str(edge["source_group"]),
            actor_id=str(edge["from_user"]),
            target_id=str(edge["to_user"]),
            correlation_id=str(edge.get("correlation_id") or _task_correlation(str(edge["edge_id"]))),
            now=now,
        )
        return task
    except (ImportError, AttributeError):
        return None


_REACTION_RUNNER: Any = None


def register_reaction_runner(runner: Any = None) -> None:
    """Register a fallback bot runner used to enqueue reactions for new receipts.

    Production resolves the active room engine's ``commonbot_emergency_runner``
    lazily (``app.room_engine.room_manager``); test/embedding harnesses without a
    room engine can register one explicitly.  Importing the app layer from a
    service is avoided except in this lazy lookup.
    """
    global _REACTION_RUNNER
    _REACTION_RUNNER = runner


def _resolve_reaction_runner() -> Any:
    if _REACTION_RUNNER is not None:
        return _REACTION_RUNNER
    try:
        from ifrontier.app.room_engine import room_manager

        engine = room_manager.get_room_engine(_room_id())
        if engine is not None:
            runner = getattr(engine, "commonbot_emergency_runner", None)
            if runner is not None:
                return runner
    except Exception:  # pragma: no cover - app layer unavailable in service-only runs
        return None
    return None


def schedule_reaction_for_delivery(
    delivery_event: Any,
    *,
    now: Any = None,
    is_first_receipt: bool = True,
    delivery_reason: Optional[str] = None,
) -> bool:
    """Route one actual delivery through the unified receiver-attention policy.

    Design 28: a stranger's private submission only enters the receiver's
    bounded reading cycle; paid/subscribed/system/natural/business exposures
    schedule the canonical delayed judgment (even if an earlier unread private
    receipt exists).  A version that has already been judged is never
    re-triggered by later paid repeats.  ``is_first_receipt`` is retained for
    callers/compatibility but is no longer sufficient to decide attention.
    """
    if delivery_event is None:
        return False
    try:
        if hasattr(news_time, "is_timed_mode") and not news_time.is_timed_mode():
            return False
        payload = getattr(delivery_event, "payload", None)
        if not isinstance(payload, Mapping):
            payload = {}
        to_player = normalize_identity(payload.get("to_player_id"))
        variant_id = str(payload.get("variant_id") or "")
        from_actor = normalize_identity(payload.get("from_actor_id"))
        reason = str(
            delivery_reason
            or payload.get("delivery_reason")
            or ""
        )
        if not to_player or not variant_id:
            return False
        now_dt = _now(now)
        from ifrontier.services.news_channel_policy import classify_delivery

        decision = classify_delivery(
            delivery_reason=reason,
            from_actor=from_actor,
            to_player=to_player,
            variant_id=variant_id,
        )
        existing_receipt = None
        try:
            existing_receipt = flow_db.get_receipt(to_player, variant_id)
        except Exception:  # noqa: BLE001
            existing_receipt = None
        existing_exposure = str(
            (existing_receipt or {}).get("first_exposure_kind") or ""
        )
        existing_was_active = bool(existing_exposure) and existing_exposure not in {
            "STRANGER_PRIVATE",
            "UNKNOWN",
        }
        # First/effective exposure is tracked independently from first receipt
        # and first judgment.  Weak stranger/unknown exposure is upgraded by a
        # later paid/subscribed/system/natural delivery.
        try:
            flow_db.mark_exposure(
                to_player,
                variant_id,
                kind=decision.exposure_kind,
                at=_iso(now_dt),
            )
        except Exception:  # noqa: BLE001
            _LOG.debug("news_flow_queue: exposure marker update failed", exc_info=True)
        # Already judged exact version: paid repeats still pay/deliver, but must
        # not create another urgent judgment.
        try:
            if flow_db.is_judged(to_player, variant_id):
                return False
        except Exception:  # noqa: BLE001
            pass
        if decision.auto_reaction:
            runner = _resolve_reaction_runner()
            if runner is None:
                return False
            scheduled = news_time.schedule_delivery_reaction(
                runner, delivery_event=delivery_event, now=now_dt
            )
            return scheduled is not None
        if decision.reading_candidate:
            # A version already exposed through an active channel (paid,
            # natural, subscribed, system, business) must not later be pulled
            # into a stranger reading cycle just because a duplicate manual
            # copy arrived; repeated mentions never buy a new attention draw.
            if existing_was_active:
                return False
            try:
                from ifrontier.services import news_attention

                news_attention.note_candidate(
                    to_player, now=now_dt, reason=decision.reason
                )
            except Exception:  # noqa: BLE001
                _LOG.debug("news_flow_queue: attention candidate hook failed", exc_info=True)
        return False
    except Exception:  # noqa: BLE001 - reaction scheduling is best-effort after delivery
        _LOG.exception("news_propagation: reaction scheduling failed after delivery")
        return False


def _ensure_suppression_ready() -> None:
    """Ensure M3 economy/suppression tables exist before our send transaction.

    ``news_suppression.pre_send_check`` joins the caller transaction and only
    lazily creates its tables outside a transaction.  Natural handlers run in a
    send transaction, so prepare the additive M3 tables here (outside the
    transaction) when the suppression module is present.  No-op while M3 is
    absent; any real init failure propagates so sends do not silently bypass
    suppression.
    """
    try:
        from ifrontier.services import news_suppression
    except (ImportError, AttributeError):
        return
    if not callable(getattr(news_suppression, "pre_send_check", None)):
        return
    try:
        from ifrontier.infra.sqlite import news_economy as econ_db

        econ_db.ensure_schema()
        econ_db.ensure_system_accounts()
    except Exception:
        _LOG.exception("news_propagation: M3 suppression schema init failed")
        raise


def _pre_send_suppression_check(
    *,
    edge_id: str,
    variant_id: str,
    root_variant_id: str,
    source_group: str,
    actor_id: str,
    to_user: str,
    channel: str,
    now: datetime,
) -> Dict[str, Any]:
    """Call ``news_suppression.pre_send_check`` for a natural send.

    The suppression module is optional while M3 is being landed: when absent we
    record ``NOT_WIRED`` and allow.  When present, errors propagate so the send
    transaction rolls back and time-core retries; a blocked decision is durable
    and the caller marks the edge ``BLOCKED`` with no delivery/retry.
    """
    try:
        from ifrontier.services import news_suppression
    except (ImportError, AttributeError):
        return {"allowed": True, "suppressed": False, "reason": "SUPPRESSION_NOT_WIRED", "wired": False}
    check = getattr(news_suppression, "pre_send_check", None)
    if not callable(check):
        return {"allowed": True, "suppressed": False, "reason": "SUPPRESSION_NOT_WIRED", "wired": False}
    decision = check(
        channel=str(channel or "NATURAL").upper(),
        opportunity_id=str(edge_id),
        variant_id=str(variant_id),
        root_variant_id=str(root_variant_id),
        source_group=str(source_group),
        actor_id=str(actor_id),
        to_user=str(to_user),
        dedupe_key=f"{str(channel or 'NATURAL').lower()}:{edge_id}",
        cutoff_at=now,
        now=now,
    )
    if not isinstance(decision, Mapping):
        raise NewsFlowError("suppression check returned an invalid decision", status_code=500, code="SUPPRESSION_INVALID")
    result = dict(decision)
    result["wired"] = True
    return result


def _task_status_by_dedupe(dedupe_key: str) -> Optional[str]:
    try:
        getter = getattr(news_time, "get_task_by_dedupe", None)
        if not callable(getter):
            return None
        task = getter(str(dedupe_key))
    except Exception:
        return None
    if not isinstance(task, Mapping):
        return None
    return str(task.get("status") or "").upper() or None


def reconcile_pending(now: Any = None) -> Dict[str, Any]:
    """Close flow rows whose time-core task expired/cancelled without a handler.

    Time-core's deadline sweep expires overdue tasks without invoking handlers,
    so a natural opportunity could otherwise stay ``PENDING`` forever.  This
    helper only reconciles flow state to the task outcome; it never delivers or
    sends anything and is safe to call from the tick hook / ``process_due``.
    """
    now_dt = _now(now)
    outcome = {"opportunities_expired": 0, "opportunities_skipped": 0, "edges_failed": 0, "edges_requeued": 0}
    for opp in flow_db.list_opportunities(status="PENDING", limit=2000):
        opp_id = str(opp["opportunity_id"])
        window_end = _parse_dt(opp.get("natural_window_end"))
        task_status = _task_status_by_dedupe(str(opp.get("dedupe_key") or ""))
        new_status = None
        reason = ""
        if window_end is not None and now_dt >= window_end:
            new_status, reason = "EXPIRED", "NATURAL_WINDOW_CLOSED"
        elif task_status in {"EXPIRED", "MISSED"}:
            new_status, reason = "EXPIRED", f"TASK_{task_status}"
        elif task_status in {"CANCELLED"}:
            new_status, reason = "SKIPPED", "TASK_CANCELLED"
        elif task_status in {"FAILED"}:
            new_status, reason = "SKIPPED", "TASK_FAILED"
        if new_status is None:
            continue
        with transaction():
            current = flow_db.get_opportunity(opp_id)
            if current is None or str(current.get("status")) != "PENDING":
                continue
            flow_db.update_opportunity(opp_id, status=new_status, reason=reason, decision_at=_iso(now_dt))
            flow_db.update_receipt(
                normalize_identity(opp.get("to_user")),
                str(opp.get("variant_id")),
                natural_opportunity_id=opp_id,
                natural_opportunity_status=new_status,
            )
        outcome["opportunities_expired" if new_status == "EXPIRED" else "opportunities_skipped"] += 1
    for edge in flow_db.list_edges(status="PENDING", limit=2000):
        edge_id = str(edge["edge_id"])
        task_status = _task_status_by_dedupe(forward_edge_dedupe_key(edge_id))
        if task_status in {"EXPIRED", "MISSED", "CANCELLED", "FAILED"}:
            mapped = "EXPIRED" if task_status in {"EXPIRED", "MISSED"} else ("CANCELLED" if task_status == "CANCELLED" else "FAILED")
            with transaction():
                current = flow_db.get_edge(edge_id)
                if current is None or str(current.get("status")) != "PENDING":
                    continue
                flow_db.update_edge(edge_id, status=mapped, error=f"TASK_{task_status}")
            outcome["edges_failed"] += 1
            continue
        planned = _parse_dt(edge.get("planned_delivered_at")) or now_dt
        if task_status is None and planned <= now_dt:
            if _enqueue_deliver_task(edge, now=now_dt) is not None:
                outcome["edges_requeued"] += 1
    return outcome


__all__ = [
    "register_reaction_runner",
    "schedule_reaction_for_delivery",
    "reconcile_pending",
    "_resolve_reaction_runner",
]
