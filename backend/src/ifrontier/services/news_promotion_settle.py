"""Batch sending and escrow settlement for M3 cash promotion.

Split out of :mod:`ifrontier.services.news_promotion` to keep both modules
focused and under the structure budget.  Public quote/accept/status entry points
remain in ``news_promotion`` and re-export ``send_due_batches`` /
``handle_promotion_batch_task``.  This module owns the due-batch send step:
pre-send suppression check, real delivery + receipt, per-send settlement,
channel-fee/refund for blocked or failed opportunities, and promotion-level
conservation checks.  Time-core calls ``handle_promotion_batch_task`` for
``NEWS_PROMOTION_BATCH`` tasks; ``send_due_batches`` is the service/fallback
driver used by direct tests.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

from ifrontier.infra.sqlite import news_delivery as nd_db
from ifrontier.infra.sqlite import news_economy as econ_db
from ifrontier.infra.sqlite.db import is_transaction_active, room_id_var, transaction
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.news_economy import (
    LEDGER_EVENT_PREFIX,
    NewsEconomyError,
    SYSTEM_PROMO_ESCROW,
    SYSTEM_REVENUE,
)
from ifrontier.services import news_suppression as suppression
from ifrontier.services.game_time import economic_now, parse_time_utc
from ifrontier.services.news import NewsService
from ifrontier.services.news_delivery_runner import deliver_targeted_recipient
from ifrontier.services.news_delivery_spec import delivery_correlation_id

PROMOTION_REASON = "PAID_PROMOTION"
CHANNEL_PROMOTION = "promotion"
BATCH_PLAN_PREFIX = "econ-promo:"
_log = logging.getLogger(__name__)


def _resolve_now(now: Any = None) -> datetime:
    if now is None:
        return economic_now()
    return parse_time_utc(now, name="now")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _ensure_ready() -> None:
    if is_transaction_active():
        return
    econ_db.ensure_schema()
    econ_db.ensure_system_accounts()
    # Same cold-room guard as the accept path: batch delivery writes the
    # delivery-plan schema, so ensure it outside this handler's transaction even
    # when a promotion predates room bootstrap or a driver skipped init.
    nd_db.ensure_schema()


def _schedule_delivery_reaction(event: Any, now_dt: datetime) -> None:
    """Schedule the timed bot-delivery reaction for a new paid delivery.

    ``deliver_targeted_recipient`` already notifies viral-flow's delivery hooks
    (natural-forward opportunities).  Bot reactions are queued here through
    time-core's standard ``schedule_delivery_reaction`` so a paid delivery can
    join the same timed decision/reaction path as any other delivery.  No
    runner (service tests / headless) or non-timed mode is a no-op; reaction
    tasks are durable and idempotent in ``news_time_tasks``.
    """
    if event is None:
        return
    try:
        from ifrontier.services import news_time as news_time_service
    except Exception:
        return
    timed = getattr(news_time_service, "is_timed_mode", None)
    if callable(timed) and not timed():
        return
    runner = None
    try:
        # Same lazy room-engine resolver as the M2/viral-flow hooks; tests may
        # supply a runner through that module's single override seam.
        from ifrontier.services import news_propagation

        resolver = getattr(news_propagation, "_resolve_reaction_runner", None)
        if callable(resolver):
            runner = resolver()
    except Exception:
        runner = None
    if runner is None:
        try:
            from ifrontier.app.room_engine import room_manager

            engine = room_manager.get_room_engine(room_id_var.get())
            runner = getattr(engine, "commonbot_emergency_runner", None) if engine is not None else None
        except Exception:
            runner = None
    if runner is None:
        return
    news_time_service.schedule_delivery_reaction(runner, delivery_event=event, now=now_dt)


def send_due_batches(now: Any = None, *, limit: Optional[int] = None) -> Dict[str, Any]:
    """Service/fallback entry: send all PENDING batches whose due_at <= now."""
    _ensure_ready()
    now_dt = _resolve_now(now)
    now_iso = _iso(now_dt)
    # Lazy expiry release keeps expired suppression budgets out of matching.
    suppression.release_expired(now=now_dt)
    due = econ_db.list_due_batch_rows(now_iso, limit=limit)
    results: List[Dict[str, Any]] = []
    for row in due:
        results.append(
            handle_promotion_batch_task(
                {
                    "payload": {
                        "promotion_id": str(row["promotion_id"]),
                        "batch_index": int(row["batch_index"]),
                    }
                },
                now=now_dt,
            )
        )
    return {
        "now": now_iso,
        "processed": len(results),
        "results": results,
        "sent_count": sum(int(r.get("sent_count") or 0) for r in results),
        "blocked_count": sum(int(r.get("blocked_count") or 0) for r in results),
        "failed_count": sum(int(r.get("failed_count") or 0) for r in results),
        "delivery_cost_cents": sum(int(r.get("delivery_cost_cents") or 0) for r in results),
        "channel_fee_cents": sum(int(r.get("channel_fee_cents") or 0) for r in results),
        "refunded_cents": sum(int(r.get("refunded_cents") or 0) for r in results),
        "suppression_paid_cents": sum(int(r.get("suppression_paid_cents") or 0) for r in results),
    }


def _batch_task_result(row: Mapping[str, Any], status: str, *, events: Optional[List[Any]] = None) -> Dict[str, Any]:
    return {
        "promotion_id": str(row["promotion_id"]),
        "batch_index": int(row["batch_index"]),
        "status": status,
        "sent_count": int(row.get("sent_count") or 0),
        "blocked_count": int(row.get("blocked_count") or 0),
        "failed_count": int(row.get("failed_count") or 0),
        "delivery_cost_cents": int(row.get("delivery_cost_cents") or 0),
        "channel_fee_cents": int(row.get("channel_fee_cents") or 0),
        "refunded_cents": int(row.get("refunded_cents") or 0),
        "suppression_paid_cents": int(row.get("suppression_paid_cents") or 0),
        "events": list(events or []),
    }


def handle_promotion_batch_task(task: Mapping[str, Any], now: Any = None) -> Dict[str, Any]:
    """Time-queue handler for ``NEWS_PROMOTION_BATCH`` (sync, idempotent)."""
    payload = task.get("payload") if isinstance(task, Mapping) else None
    if not isinstance(payload, Mapping):
        payload = task if isinstance(task, Mapping) else {}
    promotion_id = str(payload.get("promotion_id") or "").strip()
    if not promotion_id:
        return {
            "promotion_id": "",
            "batch_index": -1,
            "status": "INVALID_TASK",
            "sent_count": 0,
            "blocked_count": 0,
            "failed_count": 0,
            "events": [],
        }
    try:
        batch_index = int(payload.get("batch_index"))
    except (TypeError, ValueError):
        return {
            "promotion_id": promotion_id,
            "batch_index": -1,
            "status": "INVALID_TASK",
            "sent_count": 0,
            "blocked_count": 0,
            "failed_count": 0,
            "events": [],
        }
    now_dt = _resolve_now(now)
    _ensure_ready()
    with transaction():
        promo = econ_db.get_promotion_row(promotion_id)
        batch = econ_db.get_batch_row(promotion_id, batch_index)
        if promo is None or batch is None:
            return {
                "promotion_id": promotion_id,
                "batch_index": batch_index,
                "status": "NOT_FOUND",
                "sent_count": 0,
                "blocked_count": 0,
                "failed_count": 0,
                "events": [],
            }
        if str(batch["status"]) != "PENDING" or str(promo["status"]) != "ACTIVE":
            result = _batch_task_result(batch, "DONE")
            result["already_done"] = True
            return result
        due_dt = parse_time_utc(batch["due_at"])
        if now_dt < due_dt:
            return {
                "promotion_id": promotion_id,
                "batch_index": batch_index,
                "status": "DEFERRED",
                "due_at": str(batch["due_at"]),
                "sent_count": 0,
                "blocked_count": 0,
                "failed_count": 0,
                "events": [],
            }
        events = _send_batch_in_tx(promo, batch, now_dt=now_dt)
        return events


def _send_batch_in_tx(
    promo: Mapping[str, Any], batch: Mapping[str, Any], *, now_dt: datetime
) -> Dict[str, Any]:
    """Execute one due batch inside the caller's transaction; returns handler result."""
    promotion_id = str(promo["promotion_id"])
    batch_index = int(batch["batch_index"])
    now_iso = _iso(now_dt)
    due_at = str(batch["due_at"])
    actor = str(promo["actor_id"])
    variant_id = str(promo["variant_id"])
    source_group = str(promo["source_group"])
    card_id = str(promo["card_id"])
    price_cents = int(promo["price_per_delivery_cents"])
    fee_ratio = str(promo["channel_fee_ratio"])
    plan_id = f"{BATCH_PLAN_PREFIX}{promotion_id}"
    step_id = f"batch-{batch_index}"
    news_service = NewsService(SqliteEventStore())
    opportunities = econ_db.list_opportunity_rows(promotion_id=promotion_id, batch_index=batch_index)
    events: List[Any] = []
    sent = blocked = failed = 0
    delivery_cost = channel_fee = refunded = suppression_paid = 0
    econ_db.update_batch_row(promotion_id, batch_index, started_at=now_iso)

    for opp in opportunities:
        if str(opp["status"]) != "PENDING":
            continue
        opp_id = str(opp["opportunity_id"])
        recipient = str(opp["recipient_id"])
        decision = suppression.pre_send_check(
            channel="PROMOTION",
            opportunity_id=opp_id,
            variant_id=variant_id,
            source_group=source_group,
            actor_id=actor,
            to_user=recipient,
            dedupe_key=str(opp["dedupe_key"]),
            price_per_delivery=str(price_cents / 100.0),
            promotion_id=promotion_id,
            batch_index=batch_index,
            cutoff_at=due_at,
            channel_fee_ratio=fee_ratio,
            now=now_dt,
        )
        if not decision.get("allowed"):
            fee = int(decision.get("channel_fee_cents") or 0)
            refund = int(decision.get("refund_cents") or 0)
            paid = int(decision.get("suppression_cost_cents") or 0)
            if fee > 0:
                econ_db.move_cash_cents(
                    from_account=SYSTEM_PROMO_ESCROW,
                    to_account=SYSTEM_REVENUE,
                    amount_cents=fee,
                    event_id=f"{LEDGER_EVENT_PREFIX}channel-fee:{opp_id}",
                )
            if refund > 0:
                econ_db.move_cash_cents(
                    from_account=SYSTEM_PROMO_ESCROW,
                    to_account=actor,
                    amount_cents=refund,
                    event_id=f"{LEDGER_EVENT_PREFIX}refund:{opp_id}",
                )
            econ_db.update_opportunity_row(
                opp_id,
                status="BLOCKED",
                delivery_cost_cents=0,
                channel_fee_cents=fee,
                refunded_cents=refund,
                suppression_id=decision.get("suppression_id"),
                suppression_scope=decision.get("budget_scope"),
                suppression_paid_cents=paid,
                reason="SUPPRESSED_BY_BUDGET",
                settled_at=now_iso,
            )
            blocked += 1
            channel_fee += fee
            refunded += refund
            suppression_paid += paid
            continue

        correlation = delivery_correlation_id(plan_id, step_id, variant_id, recipient)
        try:
            outcome = deliver_targeted_recipient(
                plan_id=plan_id,
                step_id=step_id,
                channel=CHANNEL_PROMOTION,
                variant_id=variant_id,
                user_id=recipient,
                from_actor=actor,
                visibility="NORMAL",
                reason=PROMOTION_REASON,
                correlation_id=correlation,
                selection_source=f"promotion:{promo['audience_mode']}",
                produced_at=None,
                effective_delay_seconds=0,
                news_service=news_service,
                now=now_dt,
            )
        except ValueError as exc:
            # Business delivery refusal: never charged; reserved price refunded.
            _log.info(
                "promotion delivery refused promotion=%s batch=%s opportunity=%s: %s",
                promotion_id,
                batch_index,
                opp_id,
                exc,
            )
            econ_db.move_cash_cents(
                from_account=SYSTEM_PROMO_ESCROW,
                to_account=actor,
                amount_cents=price_cents,
                event_id=f"{LEDGER_EVENT_PREFIX}refund:{opp_id}",
            )
            econ_db.update_opportunity_row(
                opp_id,
                status="FAILED",
                refunded_cents=price_cents,
                reason="DELIVERY_FAILED",
                settled_at=now_iso,
            )
            failed += 1
            refunded += price_cents
            continue
        event = outcome.get("event") if isinstance(outcome, Mapping) else None
        if event is None:
            # No new delivery was written (e.g. a duplicate receipt from an
            # external writer): never charge for a non-send; refund the slot.
            econ_db.move_cash_cents(
                from_account=SYSTEM_PROMO_ESCROW,
                to_account=actor,
                amount_cents=price_cents,
                event_id=f"{LEDGER_EVENT_PREFIX}refund:{opp_id}",
            )
            econ_db.update_opportunity_row(
                opp_id,
                status="FAILED",
                refunded_cents=price_cents,
                reason="NOT_DELIVERED",
                settled_at=now_iso,
            )
            failed += 1
            refunded += price_cents
            continue
        econ_db.move_cash_cents(
            from_account=SYSTEM_PROMO_ESCROW,
            to_account=SYSTEM_REVENUE,
            amount_cents=price_cents,
            event_id=f"{LEDGER_EVENT_PREFIX}deliver:{opp_id}",
        )
        receipt = nd_db.get_receipt(plan_id, step_id, variant_id, recipient)
        econ_db.update_opportunity_row(
            opp_id,
            status="SENT",
            delivery_cost_cents=price_cents,
            delivery_id=str(outcome.get("delivery_id") or ""),
            receipt_id=str((receipt or {}).get("receipt_id") or ""),
            reason="DELIVERED",
            settled_at=now_iso,
        )
        _schedule_delivery_reaction(event, now_dt)
        sent += 1
        delivery_cost += price_cents
        events.append(event)

    completed_at = _iso(now_dt)
    summary = {
        "promotion_id": promotion_id,
        "batch_index": batch_index,
        "status": "DONE",
        "sent_count": sent,
        "blocked_count": blocked,
        "failed_count": failed,
        "delivery_cost_cents": delivery_cost,
        "channel_fee_cents": channel_fee,
        "refunded_cents": refunded,
        "suppression_paid_cents": suppression_paid,
        "completed_at": completed_at,
    }
    econ_db.update_batch_row(
        promotion_id,
        batch_index,
        status="DONE",
        sent_count=sent,
        blocked_count=blocked,
        failed_count=failed,
        delivery_cost_cents=delivery_cost,
        channel_fee_cents=channel_fee,
        refunded_cents=refunded,
        suppression_paid_cents=suppression_paid,
        completed_at=completed_at,
        result_json=json.dumps(summary, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    )
    # Promotion-level aggregate + conservation check.
    updated_promo = econ_db.get_promotion_row(promotion_id) or dict(promo)
    new_spent = int(updated_promo["spent_cents"]) + delivery_cost
    new_fee = int(updated_promo["channel_fee_cents"]) + channel_fee
    new_refund = int(updated_promo["refunded_cents"]) + refunded
    batches = econ_db.list_batch_rows(promotion_id)
    all_done = all(str(b["status"]) == "DONE" for b in batches)
    status = "COMPLETED" if all_done else "ACTIVE"
    econ_db.update_promotion_row(
        promotion_id,
        spent_cents=new_spent,
        channel_fee_cents=new_fee,
        refunded_cents=new_refund,
        status=status,
        updated_at=completed_at,
        completed_at=completed_at if all_done else None,
    )
    if all_done:
        released = int(updated_promo["released_cents"])
        reserved = int(updated_promo["reserved_cents"])
        if reserved != new_spent + new_fee + new_refund + released:
            raise NewsEconomyError(
                "promotion escrow conservation mismatch", status_code=500, code="ECONOMY_INVARIANT"
            )
    result = {**summary, "status": "DONE", "events": events}
    return result


TIME_TASK_HANDLERS = {"NEWS_PROMOTION_BATCH": handle_promotion_batch_task}


__all__ = [
    "TIME_TASK_HANDLERS",
    "handle_promotion_batch_task",
    "send_due_batches",
]
