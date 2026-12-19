"""M2-A viral propagation public service: manual/natural forwarding and handlers.

This is the compatibility facade and main flow module.  It keeps the public API
used by routes, tests and partners:

* ``forward_manual`` (``POST /news/forward`` implementation), ``process_due``;
* time-core handlers for ``NEWS_PROPAGATION_FORWARD`` / ``NEWS_PROPAGATION_DELIVER``
  (including M3 pre-send suppression and first-receipt reaction scheduling);
* hook/handler registration helpers;
* re-exports of receipt/target/read/queue helpers from the split modules
  (``news_flow_stats``, ``news_flow_natural``, ``news_flow_queue``,
  ``news_flow_read``).

The module is intentionally split by responsibility to stay small; import the
public names from here as before.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_flow as flow_db
from ifrontier.infra.sqlite.db import get_connection, room_id_var, transaction
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services import news_time
from ifrontier.services.game_time import economic_now, parse_time_utc
from ifrontier.services.news import NewsService
from ifrontier.services.news_access import can_read_variant, is_trusted_system_actor
from ifrontier.services.news_evidence_primitives import normalize_identity

from ifrontier.services.news_flow_natural import (
    _process_delivery_row,
    on_broadcast_recorded,
    on_delivery_recorded,
    on_tick,
    select_natural_targets,
    sync_new_deliveries,
)
from ifrontier.services.news_flow_queue import (
    _enqueue_deliver_task,
    _ensure_suppression_ready,
    _pre_send_suppression_check,
    _resolve_reaction_runner,
    _task_correlation,
    reconcile_pending,
    register_reaction_runner,
    schedule_reaction_for_delivery,
)
from ifrontier.services.news_flow_stats import (
    DEFAULT_FORWARD_MAX_TARGETS,
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_EDGES_PER_VARIANT,
    DEFAULT_NATURAL_PROBABILITY,
    DEFAULT_RESTRICTED_REASONS,
    DEFAULT_TARGETS_MAX,
    DEFAULT_TARGETS_MIN,
    FLOW_SEED_ENV,
    FORWARD_FOLLOWERS_LIMIT_ENV,
    FORWARD_MAX_TARGETS_ENV,
    KIND_DELIVER,
    KIND_FORWARD,
    NATURAL_ALLOW_PRIVATE_ENV,
    NATURAL_ALLOW_PROTECTED_MARKET_ENV,
    NATURAL_FALLBACK_ENV,
    NATURAL_FORWARD_PLAYERS_ENV,
    NATURAL_MAX_DEPTH_ENV,
    NATURAL_MAX_EDGES_ENV,
    NATURAL_PROBABILITY_ENV,
    NATURAL_RESTRICTED_REASONS_ENV,
    NATURAL_TARGETS_MAX_ENV,
    NATURAL_TARGETS_MIN_ENV,
    NewsFlowError,
    RESTRICTED_CARD_TAGS,
    _MANUAL_REASON,
    _NATURAL_REASON,
    _PROMOTION_REASON,
    _REASON_BY_CHANNEL,
    _delivery_row,
    _delivery_rows_for,
    _delay_bounds,
    _digest,
    _env_bool,
    _env_float,
    _env_int,
    _env_raw,
    _flow_seed,
    _iso,
    _now,
    _parse_dt,
    _room_id,
    _same_identity,
    _sample_delay,
    _sender_hop,
    _unit,
    first_effective_receipt,
    forward_edge_dedupe_key,
    forward_followers_limit,
    forward_max_targets,
    material_restriction,
    max_natural_depth,
    max_natural_edges_per_variant,
    natural_forward_dedupe_key,
    natural_forward_probability,
    natural_material_block,
    natural_targets_range,
    natural_window_seconds,
    receipt_state_for_delivery,
    source_context,
    source_observables,
)

_LOG = logging.getLogger(__name__)


def _edge_common_fields(
    *,
    edge_id: str,
    variant_id: str,
    ctx: Mapping[str, Any],
    from_user: str,
    to_user: str,
    channel: str,
    depth: int,
    sent_at: datetime,
    delay_seconds: int,
    visibility_level: str,
    delivery_reason: str,
    seed: str,
    request_key: str | None,
    correlation_id: str,
    suppress: Mapping[str, Any] | None,
) -> Dict[str, Any]:
    return {
        "edge_id": edge_id,
        "variant_id": variant_id,
        "root_variant_id": ctx["root_variant_id"],
        "source_group": ctx["source_group"],
        "from_user": from_user,
        "via_delivery_id": None,
        "parent_edge_id": None,
        "to_user": to_user,
        "channel": channel,
        "depth": depth,
        "root_published_at": ctx["root_published_at"],
        "natural_window_end": ctx["natural_window_end"],
        "sent_at": _iso(sent_at),
        "planned_delivered_at": _iso(sent_at + timedelta(seconds=max(0, int(delay_seconds)))),
        "delivered_at": None,
        "decision_at": _iso(sent_at),
        "decision_delay_seconds": 0,
        "transfer_delay_seconds": int(delay_seconds),
        "delivery_id": None,
        "visibility_level": visibility_level,
        "delivery_reason": delivery_reason,
        "status": "PENDING",
        "suppress_json": dict(suppress) if suppress is not None else None,
        "seed": seed,
        "request_key": request_key,
        "correlation_id": correlation_id,
        "error": None,
        "created_at": _iso(sent_at),
        "updated_at": _iso(sent_at),
    }


def _handle_forward_task(task: Mapping[str, Any], now: datetime) -> Dict[str, Any]:
    """Execute one natural-forward decision at its due/actual room time."""
    now_dt = _now(now)
    payload = dict(task.get("payload") or {}) if isinstance(task.get("payload"), Mapping) else {}
    opportunity_id = str(payload.get("opportunity_id") or task.get("task_id") or "")
    if not opportunity_id:
        return {"status": "DONE", "result": {"decision": "MISSING_OPPORTUNITY"}}
    flow_db.ensure_schema()
    opportunity = flow_db.get_opportunity(opportunity_id)
    if opportunity is None:
        return {"status": "DONE", "result": {"decision": "MISSING_OPPORTUNITY"}}
    if str(opportunity.get("status") or "").upper() != "PENDING":
        return {
            "status": "DONE",
            "result": {"decision": "ALREADY_DECIDED", "status": opportunity.get("status")},
        }
    variant_id = str(opportunity["variant_id"])
    sender = normalize_identity(opportunity["to_user"])
    window_end = _parse_dt(opportunity["natural_window_end"]) or now_dt
    if now_dt >= window_end:
        with transaction():
            current = flow_db.get_opportunity(opportunity_id)
            if current is not None and str(current.get("status")) == "PENDING":
                flow_db.update_opportunity(
                    opportunity_id,
                    status="EXPIRED",
                    reason="NATURAL_WINDOW_CLOSED",
                    decision_at=_iso(now_dt),
                )
                flow_db.update_receipt(sender, variant_id, natural_opportunity_status="EXPIRED")
        return {"status": "EXPIRED", "reason": "NATURAL_WINDOW_CLOSED"}
    variant = news_db.get_variant(variant_id)
    if variant is None:
        with transaction():
            flow_db.update_opportunity(
                opportunity_id,
                status="SKIPPED",
                reason="VARIANT_UNAVAILABLE",
                decision_at=_iso(now_dt),
            )
            flow_db.update_receipt(sender, variant_id, natural_opportunity_status="SKIPPED")
        return {"status": "DONE", "result": {"decision": "SKIPPED", "reason": "VARIANT_UNAVAILABLE"}}

    seed = str(opportunity.get("seed") or "")
    willing = int(opportunity.get("willing") or 0)
    ctx = source_context(variant, now=now_dt)
    hop = _sender_hop(sender, variant_id)
    targets, target_source = ([], "NOT_WILLING")
    if willing:
        targets, target_source = select_natural_targets(sender, variant_id, seed)
    if not willing or not targets:
        reason = "NOT_WILLING" if not willing else "NO_TARGETS"
        with transaction():
            current = flow_db.get_opportunity(opportunity_id)
            if current is not None and str(current.get("status")) == "PENDING":
                flow_db.update_opportunity(
                    opportunity_id,
                    status="SKIPPED",
                    reason=reason,
                    decision_at=_iso(now_dt),
                    target_count=0,
                    targets_json=[],
                )
                flow_db.update_receipt(sender, variant_id, natural_opportunity_status="SKIPPED")
        return {
            "status": "DONE",
            "result": {"decision": "SKIPPED", "reason": reason, "target_source": target_source},
        }

    edges: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    seed_base = _flow_seed()
    natural_restricted, _natural_restriction_reason = material_restriction(variant, as_of=now_dt)
    natural_visibility = "PRIVATE" if natural_restricted else "NORMAL"
    _ensure_suppression_ready()
    with transaction():
        current = flow_db.get_opportunity(opportunity_id)
        if current is None or str(current.get("status") or "").upper() != "PENDING":
            return {"status": "DONE", "result": {"decision": "ALREADY_DECIDED"}}
        if flow_db.count_edges_for_variant(variant_id) >= max_natural_edges_per_variant():
            flow_db.update_opportunity(
                opportunity_id,
                status="SKIPPED",
                reason="EDGE_LIMIT",
                decision_at=_iso(now_dt),
            )
            flow_db.update_receipt(sender, variant_id, natural_opportunity_status="SKIPPED")
            return {"status": "DONE", "result": {"decision": "SKIPPED", "reason": "EDGE_LIMIT"}}
        for target in targets:
            edge_id = f"fwd:{uuid5(NAMESPACE_URL, f'ifrontier:news-forward:{_room_id()}:{opportunity_id}:{target}')}"
            edge_seed = _digest(seed_base, "deliver-edge", opportunity_id, target)
            delay = max(1, _sample_delay(KIND_DELIVER, f"{edge_seed}|transfer"))
            edge = _edge_common_fields(
                edge_id=edge_id,
                variant_id=variant_id,
                ctx=ctx,
                from_user=sender,
                to_user=target,
                channel="NATURAL",
                depth=hop["next_depth"],
                sent_at=now_dt,
                delay_seconds=delay,
                visibility_level=natural_visibility,
                delivery_reason=_NATURAL_REASON,
                seed=edge_seed,
                request_key=None,
                correlation_id=_task_correlation(edge_id),
                suppress=None,
            )
            edge["via_delivery_id"] = hop["via_delivery_id"]
            edge["parent_edge_id"] = hop["parent_edge_id"]
            edge["decision_delay_seconds"] = int(opportunity.get("decision_delay_seconds") or 0)
            flow_db.insert_edge(edge)
            decision = _pre_send_suppression_check(
                edge_id=edge_id,
                variant_id=variant_id,
                root_variant_id=ctx["root_variant_id"],
                source_group=ctx["source_group"],
                actor_id=sender,
                to_user=target,
                channel="NATURAL",
                now=now_dt,
            )
            if not bool(decision.get("allowed", False)):
                blocked_edge = flow_db.update_edge(
                    edge_id,
                    status="BLOCKED",
                    suppress_json=decision,
                    error=str(decision.get("reason") or "SUPPRESSED"),
                )
                blocked.append({"edge_id": edge_id, "to_user": target, "reason": decision.get("reason")})
                continue
            flow_db.update_edge(edge_id, suppress_json=decision)
            task_row = _enqueue_deliver_task(edge, now=now_dt)
            edges.append(
                {
                    "edge_id": edge_id,
                    "to_user": target,
                    "status": "PENDING",
                    "depth": hop["next_depth"],
                    "transfer_delay_seconds": delay,
                    "planned_delivered_at": edge["planned_delivered_at"],
                    "task_id": (task_row or {}).get("task_id"),
                }
            )
        opportunity_status = "SENT" if edges else ("BLOCKED" if blocked else "SKIPPED")
        opportunity_reason = "" if edges else ("SUPPRESSED" if blocked else "NO_TARGETS")
        flow_db.update_opportunity(
            opportunity_id,
            status=opportunity_status,
            reason=opportunity_reason,
            decision_at=_iso(now_dt),
            targets_json=[e["to_user"] for e in edges],
            target_count=len(edges),
            attempt_count=int(opportunity.get("attempt_count") or 0) + 1,
        )
        flow_db.update_receipt(
            sender,
            variant_id,
            natural_opportunity_id=opportunity_id,
            natural_opportunity_status=opportunity_status,
        )
    return {
        "status": "DONE",
        "result": {
            "decision": opportunity_status,
            "reason": opportunity_reason,
            "target_source": target_source,
            "targets": [e["to_user"] for e in edges],
            "edges": edges,
            "blocked": blocked,
            "via_delivery_id": hop["via_delivery_id"],
            "depth": hop["next_depth"],
            "sent_at": _iso(now_dt),
        },
    }


def _deliver_edge(edge: Mapping[str, Any], *, now: datetime) -> Dict[str, Any]:
    """Deliver one PENDING edge at the actual room time; return handler result."""
    edge_id = str(edge["edge_id"])
    variant_id = str(edge["variant_id"])
    channel = str(edge.get("channel") or "MANUAL").upper()
    to_user = normalize_identity(edge.get("to_user"))
    from_user = normalize_identity(edge.get("from_user"))
    planned = _parse_dt(edge.get("planned_delivered_at"))
    if planned is not None and now < planned:
        return {
            "status": "DEFERRED",
            "due_at": _iso(planned),
            "reason": "POSITIVE_TRANSFER_DELAY",
        }
    sent_at = _parse_dt(edge.get("sent_at")) or now
    window_end = _parse_dt(edge.get("natural_window_end")) or now
    if channel == "NATURAL" and sent_at >= window_end:
        with transaction():
            flow_db.update_edge(edge_id, status="EXPIRED", error="SENT_AFTER_NATURAL_WINDOW")
        return {"status": "EXPIRED", "reason": "SENT_AFTER_NATURAL_WINDOW"}

    variant = news_db.get_variant(variant_id)
    if variant is None:
        with transaction():
            flow_db.update_edge(edge_id, status="CANCELLED", error="VARIANT_NOT_FOUND")
        return {"status": "DONE", "result": {"edge_id": edge_id, "status": "CANCELLED", "reason": "VARIANT_NOT_FOUND"}}

    ctx = source_context(variant, now=now)
    if channel == "NATURAL":
        restricted, restriction_reason = natural_material_block(variant, as_of=now)
        if restricted:
            # Defensive: a natural edge should only exist for eligible material.
            with transaction():
                flow_db.update_edge(
                    edge_id, status="BLOCKED", error=f"RESTRICTED_MATERIAL:{restriction_reason}"
                )
            return {"status": "DONE", "result": {"edge_id": edge_id, "status": "BLOCKED", "reason": "RESTRICTED_MATERIAL"}}
    visibility = str(edge.get("visibility_level") or ("NORMAL" if channel != "MANUAL" else ""))
    if not visibility:
        restricted, _reason = material_restriction(variant, as_of=now)
        visibility = "PRIVATE" if restricted else "NORMAL"
    reason = str(edge.get("delivery_reason") or _REASON_BY_CHANNEL.get(channel, "FORWARD"))
    try:
        correlation = UUID(str(edge.get("correlation_id"))) if edge.get("correlation_id") else None
    except (TypeError, ValueError):
        correlation = None
    service = NewsService(SqliteEventStore())
    try:
        delivery_id, delivery_event = service.deliver_variant(
            variant_id=variant_id,
            to_player_id=to_user,
            from_actor_id=from_user,
            visibility_level=visibility,
            delivery_reason=reason,
            correlation_id=correlation,
            now=now,
        )
    except ValueError as exc:
        # Sender lost read access or variant vanished: do not retry forever.
        if "not accessible to sender" in str(exc):
            with transaction():
                flow_db.update_edge(edge_id, status="CANCELLED", error="SENDER_NOT_ACCESSIBLE")
            return {"status": "DONE", "result": {"edge_id": edge_id, "status": "CANCELLED", "reason": "SENDER_NOT_ACCESSIBLE"}}
        raise

    events: List[Any] = []
    actual_delivered_at = _iso(now)
    if delivery_event is not None:
        events.append(delivery_event)
        raw_dt = _parse_dt((delivery_event.payload or {}).get("delivered_at"))
        if raw_dt is not None:
            actual_delivered_at = _iso(raw_dt)
    delivery_row = _delivery_row(str(delivery_id)) if delivery_id else None
    if delivery_row is None:
        # Defensive: deliver_variant returned no row (should not happen).
        with transaction():
            flow_db.update_edge(edge_id, status="FAILED", error="DELIVERY_ROW_MISSING")
        return {"status": "FAILED", "reason": "DELIVERY_ROW_MISSING"}
    if delivery_event is None:
        actual_delivered_at = str(delivery_row.get("delivered_at") or actual_delivered_at)
    receipt_result: Dict[str, Any] = {}
    with transaction():
        current = flow_db.get_edge(edge_id)
        if current is None or str(current.get("status") or "").upper() != "PENDING":
            return {"status": "DONE", "result": {"edge_id": edge_id, "status": "ALREADY_DONE"}}
        flow_db.update_edge(
            edge_id,
            status="DELIVERED",
            delivery_id=str(delivery_id),
            delivered_at=actual_delivered_at,
            visibility_level=visibility,
            delivery_reason=reason,
        )
        if not flow_db.is_delivery_seen(str(delivery_id)):
            flow_db.mark_delivery_seen(
                delivery_id=str(delivery_id),
                variant_id=variant_id,
                to_user=to_user,
                delivered_at=actual_delivered_at,
                seen_at=_iso(now),
            )
        receipt_result = _process_delivery_row(delivery_row, now=now, source="edge")
    # First effective receipt only: hand the new delivery to time-core's bot
    # reaction scheduler (market-bots owns delay/dedupe).  Duplicate mentions of
    # the same version do not re-trigger bot reactions.
    reaction_scheduled = False
    if delivery_event is not None:
        # Policy decides: active/paid/subscribed/system/natural exposures get a
        # judgment task; a stranger's private submission becomes a bounded
        # reading-cycle candidate instead (design 28 / M1).  A later paid
        # exposure of the same version is evaluated even when not first receipt.
        reaction_scheduled = schedule_reaction_for_delivery(
            delivery_event,
            now=now,
            is_first_receipt=bool(receipt_result.get("is_first")),
        )
    return {
        "status": "DONE",
        "events": events,
        "result": {
            "edge_id": edge_id,
            "status": "DELIVERED",
            "delivery_id": str(delivery_id),
            "to_user": to_user,
            "delivered_at": actual_delivered_at,
            "channel": channel,
            "depth": int(edge.get("depth") or 0),
            "is_first_receipt": bool(receipt_result.get("is_first")),
            "reaction_scheduled": reaction_scheduled,
        },
    }


def _handle_deliver_task(task: Mapping[str, Any], now: datetime) -> Dict[str, Any]:
    now_dt = _now(now)
    payload = dict(task.get("payload") or {}) if isinstance(task.get("payload"), Mapping) else {}
    edge_id = str(payload.get("edge_id") or "")
    if not edge_id:
        return {"status": "DONE", "result": {"status": "MISSING_EDGE"}}
    flow_db.ensure_schema()
    edge = flow_db.get_edge(edge_id)
    if edge is None:
        return {"status": "DONE", "result": {"edge_id": edge_id, "status": "MISSING_EDGE"}}
    status = str(edge.get("status") or "").upper()
    if status != "PENDING":
        return {"status": "DONE", "result": {"edge_id": edge_id, "status": f"ALREADY_{status}"}}
    return _deliver_edge(edge, now=now_dt)


def _edge_response(edge: Mapping[str, Any]) -> Dict[str, Any]:
    # Only this hop's public-safe outcome: never expose the sender's hidden
    # parent edge/delivery lineage or unseen source-root metadata.
    return {
        "edge_id": str(edge.get("edge_id") or ""),
        "to_user": str(edge.get("to_user") or ""),
        "from_user": str(edge.get("from_user") or ""),
        "status": str(edge.get("status") or ""),
        "channel": str(edge.get("channel") or ""),
        "transfer_delay_seconds": int(edge.get("transfer_delay_seconds") or 0),
        "sent_at": edge.get("sent_at"),
        "planned_delivered_at": edge.get("planned_delivered_at"),
        "delivered_at": edge.get("delivered_at"),
        "delivery_id": edge.get("delivery_id"),
        "visibility_level": edge.get("visibility_level"),
    }


def _sender_visible_root(actor: str, variant_id: str, ctx: Mapping[str, Any]) -> bool:
    """Whether the sender may be told about the source root / its window.

    A recipient knows the exact versions they received.  Forwarding a child
    whose root was never delivered to the sender must not reveal the hidden
    root id or the root's timestamps (legacy-guard audit).  The exact variant
    being forwarded is obviously known, so forwarding a root may mention it.
    """
    root_id = str(ctx.get("root_variant_id") or "")
    if not root_id:
        return False
    if root_id == str(variant_id or ""):
        return True
    return bool(_delivery_rows_for(normalize_identity(actor), root_id))


def _manual_response(
    *,
    actor: str,
    variant_id: str,
    ctx: Mapping[str, Any],
    edges: Sequence[Mapping[str, Any]],
    request_key: str | None,
    idempotent: bool,
    visible_root: bool,
) -> Dict[str, Any]:
    response: Dict[str, Any] = {
        "ok": True,
        "mode": "MANUAL",
        "actor_id": actor,
        "from_user": actor,
        "variant_id": variant_id,
        "card_id": ctx["root_card_id"],
        "source_group": ctx["source_group"],
        "request_key": request_key,
        "idempotent": bool(idempotent),
        "count": len(edges),
        "targets": [_edge_response(edge) for edge in edges],
        "edges": [_edge_response(edge) for edge in edges],
        "suppression": "NOT_APPLICABLE",
        "delay_range": list(_delay_bounds(KIND_DELIVER)),
    }
    if visible_root:
        response.update(
            {
                "root_variant_id": ctx["root_variant_id"],
                "root_published_at": ctx["root_published_at"],
                "natural_window_end": ctx["natural_window_end"],
                "visible_root_variant_id": ctx["root_variant_id"],
            }
        )
    return response


def _target_known(target: str) -> bool:
    try:
        if get_connection().execute(
            "SELECT 1 FROM news_users WHERE user_id = ? LIMIT 1", (target,)
        ).fetchone() is not None:
            return True
    except sqlite3.OperationalError:
        return True
    try:
        return (
            get_connection().execute(
                "SELECT 1 FROM accounts WHERE account_id = ? LIMIT 1", (target,)
            ).fetchone()
            is not None
        )
    except sqlite3.OperationalError:
        return True


def _normalize_targets(
    *,
    actor: str,
    variant: Mapping[str, Any],
    to_player_ids: Optional[Sequence[Any]],
    followers: bool,
) -> List[str]:
    max_targets = forward_max_targets()
    actor_norm = normalize_identity(actor)
    explicit: List[str] = []
    if to_player_ids is not None:
        if isinstance(to_player_ids, (str, bytes)) or not isinstance(to_player_ids, Iterable):
            raise NewsFlowError("to_player_ids must be a list", status_code=400, code="INVALID_TARGETS")
        for raw in to_player_ids:
            target = normalize_identity(raw)
            if not target:
                continue
            if _same_identity(actor_norm, target):
                raise NewsFlowError("cannot forward a variant to yourself", status_code=400, code="INVALID_TARGET")
            explicit.append(target)
    targets: List[str] = []
    seen: set[str] = set()
    for target in explicit:
        if target not in seen:
            seen.add(target)
            targets.append(target)
    if followers:
        try:
            follower_ids = news_db.list_followers(followee_id=actor_norm, limit=forward_followers_limit())
        except Exception:
            follower_ids = []
        for raw in follower_ids:
            target = normalize_identity(raw)
            if not target or _same_identity(actor_norm, target):
                continue
            if target not in seen:
                seen.add(target)
                targets.append(target)
    if not targets:
        raise NewsFlowError(
            "at least one target is required (to_player_ids or followers=true)",
            status_code=400,
            code="TARGET_REQUIRED",
        )
    if len(targets) > max_targets:
        raise NewsFlowError(
            f"too many targets (max {max_targets})", status_code=400, code="TOO_MANY_TARGETS"
        )
    unknown = [target for target in targets if not _target_known(target)]
    if unknown:
        raise NewsFlowError("one or more targets are unknown", status_code=400, code="UNKNOWN_TARGET")
    return targets


def forward_manual(
    *,
    actor: str,
    variant_id: str,
    to_player_ids: Optional[Sequence[Any]] = None,
    followers: bool = False,
    request_key: Optional[str] = None,
    now: Any = None,
) -> Dict[str, Any]:
    """Player-initiated targeted forward: readable variant, positive delay, idempotent.

    Only a normal news delivery is created per target after the transfer delay;
    ownership, collection instances, action credentials and unique rights are
    never copied.  Manual targeted sharing is not suppressible (设计 25 §5);
    private/restricted material keeps PRIVATE visibility on the forwarded copy.
    """
    flow_db.ensure_schema()
    now_dt = _now(now)
    actor_norm = normalize_identity(actor)
    variant_id = str(variant_id or "").strip()
    if not actor_norm:
        raise NewsFlowError("actor is required", status_code=400, code="ACTOR_REQUIRED")
    if not variant_id:
        raise NewsFlowError("variant_id is required", status_code=400, code="VARIANT_REQUIRED")
    key = str(request_key or "").strip() or None
    variant = news_db.get_variant(variant_id)
    if variant is None or not can_read_variant(actor_norm, variant):
        # Same generic answer for missing and unreadable versions (no oracle).
        raise NewsFlowError("variant not found or not accessible", status_code=404, code="VARIANT_NOT_ACCESSIBLE")
    targets = _normalize_targets(
        actor=actor_norm,
        variant=variant,
        to_player_ids=to_player_ids,
        followers=bool(followers),
    )
    ctx = source_context(variant, now=now_dt)
    visible_root = _sender_visible_root(actor_norm, variant_id, ctx)
    seed_base = _flow_seed()
    restricted, _reason = material_restriction(variant, as_of=now_dt)
    visibility = "PRIVATE" if restricted else "NORMAL"
    hop = _sender_hop(actor_norm, variant_id)
    if hop["next_depth"] > max_natural_depth():
        raise NewsFlowError("forwarding depth limit reached", status_code=409, code="DEPTH_LIMIT")

    with transaction():
        if key is not None:
            existing = flow_db.find_edges_by_request_key(
                from_user=actor_norm, request_key=key, channel="MANUAL"
            )
            if existing:
                same_variant = all(str(e.get("variant_id")) == variant_id for e in existing)
                same_targets = {str(e.get("to_user")) for e in existing} == set(targets)
                if not (same_variant and same_targets):
                    raise NewsFlowError(
                        "request_key already used for a different forward request",
                        status_code=409,
                        code="IDEMPOTENCY_KEY_CONFLICT",
                    )
                return _manual_response(
                    actor=actor_norm,
                    variant_id=variant_id,
                    ctx=ctx,
                    edges=existing,
                    request_key=key,
                    idempotent=True,
                    visible_root=visible_root,
                )
        created_edges: List[Dict[str, Any]] = []
        # F-审计/round 26: the per-variant edge cap must also bound MANUAL
        # forwarding across *different* request keys.  Without this check a
        # client could clone the same material to the same/different targets
        # with fresh keys and grow unbounded edges/receipts.  Replayed keys are
        # returned earlier by idempotency and are not counted again.
        current_edges = flow_db.count_edges_for_variant(variant_id)
        if current_edges + len(targets) > max_natural_edges_per_variant():
            raise NewsFlowError(
                "forward edge limit reached for this variant",
                status_code=409,
                code="EDGE_LIMIT",
            )
        for target in targets:
            if key is not None:
                edge_id = f"fwd:{uuid5(NAMESPACE_URL, f'ifrontier:news-forward:manual:{_room_id()}:{actor_norm}:{key}:{variant_id}:{target}')}"
            else:
                edge_id = f"fwd:{uuid4()}"
            edge_seed = _digest(seed_base, "manual-edge", key or "", actor_norm, variant_id, target)
            delay = max(1, _sample_delay(KIND_DELIVER, f"{edge_seed}|transfer"))
            edge = _edge_common_fields(
                edge_id=edge_id,
                variant_id=variant_id,
                ctx=ctx,
                from_user=actor_norm,
                to_user=target,
                channel="MANUAL",
                depth=hop["next_depth"],
                sent_at=now_dt,
                delay_seconds=delay,
                visibility_level=visibility,
                delivery_reason=_MANUAL_REASON,
                seed=edge_seed,
                request_key=key,
                correlation_id=_task_correlation(edge_id),
                suppress=None,
            )
            edge["via_delivery_id"] = hop["via_delivery_id"]
            edge["parent_edge_id"] = hop["parent_edge_id"]
            stored = flow_db.insert_edge(edge)
            _enqueue_deliver_task(stored, now=now_dt)
            created_edges.append(stored)
        return _manual_response(
            actor=actor_norm,
            variant_id=variant_id,
            ctx=ctx,
            edges=created_edges,
            request_key=key,
            idempotent=False,
            visible_root=visible_root,
        )


def _fallback_process_due(now_dt: datetime, *, limit: int = 64) -> Dict[str, Any]:
    """Service-only fallback when ``news_time`` is unavailable (never a second queue)."""
    outcome = {"now": _iso(now_dt), "completed": 0, "expired": 0, "failed": 0}
    processed = 0
    opportunities = flow_db.list_due_opportunities(now_dt, limit=limit)
    for opp in opportunities:
        if processed >= limit:
            break
        processed += 1
        task = {"task_id": opp["opportunity_id"], "payload": {"opportunity_id": opp["opportunity_id"]}}
        try:
            result = _handle_forward_task(task, now_dt)
            processed_outcome = str(result.get("status") or "DONE").upper()
        except Exception:  # noqa: BLE001
            outcome["failed"] += 1
            continue
        if processed_outcome == "EXPIRED":
            outcome["expired"] += 1
        else:
            outcome["completed"] += 1
    edges = [
        e
        for e in flow_db.list_edges(status="PENDING", limit=limit)
        if (_parse_dt(e.get("planned_delivered_at")) or now_dt) <= now_dt
    ]
    for edge in edges:
        if processed >= limit:
            break
        processed += 1
        task = {"task_id": edge["edge_id"], "payload": {"edge_id": edge["edge_id"]}}
        try:
            result = _handle_deliver_task(task, now_dt)
        except Exception:  # noqa: BLE001
            outcome["failed"] += 1
            continue
        if str(result.get("status") or "").upper() == "EXPIRED":
            outcome["expired"] += 1
        else:
            outcome["completed"] += 1
    return outcome


def process_due(
    now: Any = None,
    *,
    limit: int | None = None,
    handlers: Optional[Mapping[str, Callable[..., Any]]] = None,
    runner: Any = None,
) -> Dict[str, Any]:
    """Catch up deliveries, then execute due propagation (and registered) tasks.

    Production uses time-core's ``process_due_tasks`` with our registered
    handlers; this helper is the single test/experiment entrypoint and also
    delegates to time-core when available.
    """
    flow_db.ensure_schema()
    now_dt = _now(now)
    ensure_time_registration()
    sync_stats = sync_new_deliveries(now_dt, limit=500)
    handler_map: Dict[str, Callable[..., Any]] = {}
    if runner is not None:
        register_reaction_runner(runner)
    try:
        if runner is not None:
            handler_map.update(news_time.default_handlers(runner))
    except Exception:
        pass
    handler_map.update(
        {
            KIND_FORWARD: _handle_forward_task,
            KIND_DELIVER: _handle_deliver_task,
        }
    )
    if handlers:
        handler_map.update(dict(handlers))
    if hasattr(news_time, "process_due_tasks"):
        outcome = news_time.process_due_tasks(now=now_dt, handlers=handler_map, limit=limit)
    else:  # pragma: no cover - in-tree news_time always exposes it
        outcome = _fallback_process_due(now_dt, limit=int(limit or 64))
    reconciled = reconcile_pending(now_dt)
    return {"sync": sync_stats, "tasks": outcome, "reconciled": reconciled}


_REGISTERED = {"done": False}


def register_news_time_hooks() -> None:
    """Register handlers and best-effort delivery/broadcast/tick hooks (idempotent)."""
    try:
        news_time.register_handler(KIND_FORWARD, _handle_forward_task)
        news_time.register_handler(KIND_DELIVER, _handle_deliver_task)
        news_time.register_delivery_hook(on_delivery_recorded)
        news_time.register_broadcast_hook(on_broadcast_recorded)
        news_time.register_tick_hook(on_tick)
        _REGISTERED["done"] = True
    except Exception:  # pragma: no cover - time-core may be partially imported in isolation
        _LOG.debug("news_propagation: time-core hook registration deferred", exc_info=True)


def ensure_time_registration() -> None:
    """Re-register hooks if a test cleared time-core registries."""
    try:
        registered = set(news_time.registered_handlers().keys())
    except Exception:
        registered = set()
    if KIND_FORWARD in registered and KIND_DELIVER in registered and _REGISTERED["done"]:
        return
    register_news_time_hooks()


# Production imports (app.main -> news_flow_api -> news_propagation) must wire
# the forward/deliver handlers and the delivery/broadcast/tick hooks even when
# no room-level tick has run yet.  Idempotent; missing time-core is tolerated.
register_news_time_hooks()


__all__ = [
    "KIND_FORWARD",
    "KIND_DELIVER",
    "NATURAL_PROBABILITY_ENV",
    "NATURAL_ALLOW_PRIVATE_ENV",
    "NATURAL_ALLOW_PROTECTED_MARKET_ENV",
    "NATURAL_FORWARD_PLAYERS_ENV",
    "NATURAL_FALLBACK_ENV",
    "NATURAL_TARGETS_MIN_ENV",
    "NATURAL_TARGETS_MAX_ENV",
    "NATURAL_MAX_DEPTH_ENV",
    "NATURAL_MAX_EDGES_ENV",
    "FLOW_SEED_ENV",
    "FORWARD_MAX_TARGETS_ENV",
    "NewsFlowError",
    "natural_window_seconds",
    "natural_forward_probability",
    "natural_targets_range",
    "max_natural_depth",
    "forward_max_targets",
    "source_context",
    "material_restriction",
    "natural_material_block",
    "first_effective_receipt",
    "receipt_state_for_delivery",
    "natural_forward_dedupe_key",
    "forward_edge_dedupe_key",
    "is_natural_actor",
    "select_natural_targets",
    "sync_new_deliveries",
    "forward_manual",
    "process_due",
    "on_delivery_recorded",
    "on_broadcast_recorded",
    "on_tick",
    "register_news_time_hooks",
    "ensure_time_registration",
    "register_reaction_runner",
    "schedule_reaction_for_delivery",
    "_resolve_reaction_runner",
    "source_observables",
]
