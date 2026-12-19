"""M2-A natural-forward eligibility, receipt ledger update and delivery hooks.

Owns the server-driven natural-forward decision setup (AI/bot recipients,
target selection from follows/contracts/reachable pool, one opportunity per
recipient+exact variant, window/materal checks), the ledger/opportunity update
for newly imported deliveries, and the time-core delivery/broadcast/tick hooks
that catch up receipts.  Actual send/delivery executes in
``news_propagation``; queue enqueue/suppression helpers live in
``news_flow_queue``.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from uuid import NAMESPACE_URL, uuid5

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_flow as flow_db
from ifrontier.infra.sqlite.db import get_connection, room_id_var, transaction
from ifrontier.services import news_time
from ifrontier.services.news_access import is_trusted_system_actor
from ifrontier.services.news_channel_policy import (
    classify_delivery,
    natural_seed_allowed,
)
from ifrontier.services.news_evidence_primitives import identity_variants, normalize_identity

from ifrontier.services.news_flow_queue import _enqueue_forward_task, reconcile_pending
from ifrontier.services.news_flow_stats import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_MAX_EDGES_PER_VARIANT,
    DEFAULT_TARGETS_MAX,
    DEFAULT_TARGETS_MIN,
    KIND_FORWARD,
    NATURAL_ALLOW_PRIVATE_ENV,
    NATURAL_ALLOW_PROTECTED_MARKET_ENV,
    NATURAL_FALLBACK_ENV,
    NATURAL_FORWARD_PLAYERS_ENV,
    NATURAL_TARGETS_MAX_ENV,
    NATURAL_TARGETS_MIN_ENV,
    NewsFlowError,
    _MANUAL_REASON,
    _NATURAL_REASON,
    _PROMOTION_REASON,
    _delivery_row,
    _delivery_rows_for,
    _digest,
    _edges_for_delivery,
    _env_bool,
    _env_int,
    _first_delivery_row_for,
    _flow_seed,
    _ident_set,
    _iso,
    _now,
    _parse_dt,
    _room_id,
    _same_identity,
    _sample_delay,
    _sender_hop,
    _unit,
    forward_edge_dedupe_key,
    max_natural_depth,
    max_natural_edges_per_variant,
    natural_forward_dedupe_key,
    natural_forward_probability,
    natural_material_block,
    natural_targets_range,
    natural_window_seconds,
    source_context,
)

_LOG = logging.getLogger(__name__)


def is_natural_actor(user_id: Any) -> bool:
    """Whether a recipient gets a server-driven natural-forward opportunity.

    Default: AI/bot recipients only (human players decide through
    ``POST /news/forward``).  ``IF_NEWS_NATURAL_FORWARD_PLAYERS=1`` is the
    explicit experimental override used for scripted human-like simulations.
    """
    user = normalize_identity(user_id)
    if not user or is_trusted_system_actor(user):
        return False
    if user in {"public", "anonymous", "observer:public"}:
        return False
    if _env_bool(NATURAL_FORWARD_PLAYERS_ENV, False):
        return True
    if user.startswith("mm:"):
        return False
    try:
        row = get_connection().execute(
            "SELECT owner_type FROM accounts WHERE account_id = ? LIMIT 1", (user,)
        ).fetchone()
        if row is not None and str(row["owner_type"] or "").strip().lower() == "bot":
            return True
    except sqlite3.OperationalError:
        pass
    return user.startswith(("bot:", "commonbot:"))


def _reachable_users() -> List[str]:
    try:
        raw = news_db.list_all_users(limit=5000)
    except Exception:
        return []
    out: List[str] = []
    seen: set[str] = set()
    for value in raw:
        user = normalize_identity(value)
        if not user or user in seen or is_trusted_system_actor(user):
            continue
        if user in {"public", "anonymous", "observer:public"}:
            continue
        seen.add(user)
        out.append(user)
    return sorted(out)


def _excluded_targets(sender: str, variant_id: str) -> set[str]:
    excluded = _ident_set([sender])
    try:
        rows = get_connection().execute(
            "SELECT DISTINCT to_player_id FROM news_deliveries WHERE variant_id = ?",
            (str(variant_id),),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    excluded |= _ident_set(str(r["to_player_id"]) for r in rows)
    for edge in flow_db.list_edges(
        variant_id=str(variant_id), status=("PENDING", "DELIVERED"), limit=5000
    ):
        excluded |= _ident_set([edge.get("to_user")])
        excluded |= _ident_set([edge.get("from_user")])
    return excluded


def _contract_contacts(sender: str) -> set[str]:
    """Counterparties of the sender's contracts (trade/contract contacts)."""
    sender_norm = normalize_identity(sender)
    like = f'%"{sender_norm}"%'
    try:
        rows = get_connection().execute(
            "SELECT creator_id, parties_json, required_signers_json, signed_parties_json, "
            "invited_parties_json FROM contracts "
            "WHERE creator_id = ? OR parties_json LIKE ? OR required_signers_json LIKE ? "
            "OR signed_parties_json LIKE ? OR invited_parties_json LIKE ? LIMIT 500",
            (sender_norm, like, like, like, like),
        ).fetchall()
    except sqlite3.OperationalError:
        return set()
    contacts: set[str] = set()
    for row in rows:
        members: set[str] = set()
        for key in (
            "parties_json",
            "required_signers_json",
            "signed_parties_json",
            "invited_parties_json",
        ):
            parsed = flow_db.json_load(row[key], [])
            if isinstance(parsed, list):
                members.update(normalize_identity(v) for v in parsed if v)
        creator = normalize_identity(row["creator_id"])
        if creator:
            members.add(creator)
        if not any(_same_identity(sender_norm, member) for member in members):
            continue
        for member in members:
            if member and not _same_identity(sender_norm, member):
                contacts.add(member)
    return contacts


def _related_candidates(sender: str, pool: set[str]) -> List[str]:
    found: List[str] = []
    seen: set[str] = set()

    def _add(values: Iterable[Any]) -> None:
        for value in values:
            user = normalize_identity(value)
            if user and user in pool and user not in seen and not _same_identity(sender, user):
                seen.add(user)
                found.append(user)

    try:
        _add(news_db.list_following(sender, limit=500))
    except Exception:
        pass
    try:
        _add(news_db.list_followers(sender, limit=500))
    except Exception:
        pass
    _add(_contract_contacts(sender))
    return sorted(found)


def _sample_targets(seed: str, candidates: Sequence[str], *, min_count: int, max_count: int) -> List[str]:
    unique = sorted({normalize_identity(c) for c in candidates if normalize_identity(c)})
    if not unique:
        return []
    high = min(max_count, len(unique))
    low = min(min_count, high)
    if high <= 0:
        return []
    span = high - low + 1
    count = low + int(_unit(seed, "target_count") * span)
    count = max(1, min(high, count))
    ranked = sorted(unique, key=lambda user: (_unit(seed, "target", user), user))
    return ranked[:count]


def select_natural_targets(sender: str, variant_id: str, seed: str) -> Tuple[List[str], str]:
    """Pick 1–3 next-hop recipients from relations, else reachable users."""
    pool = set(_reachable_users())
    excluded = _excluded_targets(sender, variant_id)
    candidates = {user for user in pool if user not in excluded}
    low, high = natural_targets_range()
    related = _related_candidates(sender, candidates)
    if related:
        return _sample_targets(seed, related, min_count=low, max_count=high), "RELATION"
    if _env_bool(NATURAL_FALLBACK_ENV, True):
        return _sample_targets(seed, sorted(candidates), min_count=low, max_count=high), "REACHABLE"
    return [], "NO_RELATION"


def _channel_for_reason(reason: Any, visibility: Any) -> str:
    key = str(reason or "").strip().upper()
    if key == "BROADCAST":
        return "BROADCAST"
    if key in {_MANUAL_REASON, "LEGACY_PROPAGATION"}:
        return "MANUAL"
    if key in {_NATURAL_REASON, "SOCIAL_PROPAGATION"}:
        return "NATURAL"
    if key == "PAID_PROMOTION":
        return "PROMOTION"
    if key == "PURCHASED":
        return "PURCHASE"
    if str(visibility or "").strip().upper() == "PRIVATE":
        return "PRIVATE"
    return "DELIVERY"


def _upsert_receipt_for_delivery(delivery_row: Mapping[str, Any], *, now: datetime) -> Dict[str, Any]:
    user = normalize_identity(delivery_row.get("to_player_id"))
    variant_id = str(delivery_row.get("variant_id") or "")
    variant = news_db.get_variant(variant_id)
    if not user or not variant_id or variant is None:
        raise NewsFlowError("delivery references an unavailable variant", status_code=404, code="VARIANT_NOT_AVAILABLE")
    ctx = source_context(variant, now=now)
    first = _first_delivery_row_for(user, variant_id)
    if first is None:
        first = dict(delivery_row)
    deliveries = _delivery_rows_for(user, variant_id)
    first_at = _parse_dt(first.get("delivered_at")) or _now(now)
    last_at = _parse_dt(deliveries[-1].get("delivered_at")) if deliveries else first_at
    edge_rows = _edges_for_delivery(str(first.get("delivery_id") or ""))
    first_edge_id = str(edge_rows[0]["edge_id"]) if edge_rows else None
    existing = flow_db.get_receipt(user, variant_id)
    created_at = existing.get("created_at") if existing else _iso(now)
    receipt_row = {
        "user_id": user,
        "variant_id": variant_id,
        "root_variant_id": ctx["root_variant_id"],
        "source_group": ctx["source_group"],
        "first_delivery_id": str(first.get("delivery_id") or ""),
        "first_delivered_at": _iso(first_at),
        "first_channel": _channel_for_reason(first.get("delivery_reason"), first.get("visibility_level")),
        "first_from_actor": normalize_identity(first.get("from_actor_id")),
        "mention_count": max(1, len(deliveries)),
        "last_mentioned_at": _iso(last_at or first_at),
        "last_delivery_id": str((deliveries[-1] if deliveries else first).get("delivery_id") or ""),
        "first_edge_id": first_edge_id,
        "natural_opportunity_id": existing.get("natural_opportunity_id") if existing else None,
        "natural_opportunity_status": existing.get("natural_opportunity_status") if existing else None,
        "created_at": created_at,
        "updated_at": _iso(now),
    }
    ledger = flow_db.upsert_receipt(receipt_row)
    return ledger


def _ensure_natural_opportunity(
    variant: Mapping[str, Any], first_delivery: Mapping[str, Any], *, now: datetime
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """Create (once) the recipient's only natural-forward opportunity for a variant."""
    user = normalize_identity(first_delivery.get("to_player_id"))
    variant_id = str(variant.get("variant_id") or "")
    first_delivery_id = str(first_delivery.get("delivery_id") or "")
    if not user or not variant_id:
        return None, False
    ledger = flow_db.get_receipt(user, variant_id)
    existing = flow_db.get_opportunity_for(user, variant_id)
    if existing is not None:
        if ledger is not None:
            flow_db.update_receipt(
                user,
                variant_id,
                natural_opportunity_id=str(existing["opportunity_id"]),
                natural_opportunity_status=str(existing["status"]),
            )
        return existing, False
    if not is_natural_actor(user):
        return None, False

    ctx = source_context(variant, now=now)
    first_at = _parse_dt(first_delivery.get("delivered_at")) or _now(now)
    window_end = ctx["_window_end_dt"]
    dedupe_key = natural_forward_dedupe_key(user, variant_id)
    seed = _digest(_flow_seed(), "natural", variant_id, user, first_delivery_id)
    opportunity_id = f"nfo:{uuid5(NAMESPACE_URL, f'ifrontier:nfo:{_room_id()}:{user}:{variant_id}')}"

    status = "PENDING"
    reason = ""
    decision_due_at = first_at
    decision_delay = 0
    roll: Optional[float] = None
    willing: Optional[int] = None
    target_hint = ""

    if first_at >= window_end:
        status = "EXPIRED"
        reason = "OUTSIDE_NATURAL_WINDOW"
    else:
        material_blocked, material_reason = natural_material_block(variant, as_of=first_at)
        if material_blocked:
            status = "SKIPPED"
            reason = f"RESTRICTED_MATERIAL:{material_reason}"
        else:
            roll = round(_unit(seed, "willing"), 6)
            willing = 1 if roll < natural_forward_probability() else 0
            decision_delay = _sample_delay(KIND_FORWARD, f"{seed}|decision")
            decision_due_at = first_at + timedelta(seconds=decision_delay)
            if not willing:
                status = "SKIPPED"
                reason = "NOT_WILLING"
            elif decision_due_at >= window_end:
                status = "EXPIRED"
                reason = "WINDOW_CLOSED_BEFORE_DECISION"
            else:
                hop = _sender_hop(user, variant_id)
                if hop["next_depth"] > max_natural_depth():
                    status = "SKIPPED"
                    reason = "DEPTH_LIMIT"
                elif flow_db.count_edges_for_variant(variant_id) >= max_natural_edges_per_variant():
                    status = "SKIPPED"
                    reason = "EDGE_LIMIT"

    row = {
        "opportunity_id": opportunity_id,
        "dedupe_key": dedupe_key,
        "variant_id": variant_id,
        "root_variant_id": ctx["root_variant_id"],
        "source_group": ctx["source_group"],
        "to_user": user,
        "first_delivery_id": first_delivery_id or None,
        "first_delivered_at": _iso(first_at),
        "root_published_at": ctx["root_published_at"],
        "natural_window_end": ctx["natural_window_end"],
        "decision_due_at": _iso(decision_due_at),
        "decision_at": None,
        "decision_delay_seconds": int(decision_delay),
        "status": status,
        "seed": seed,
        "roll": roll,
        "willing": willing,
        "targets_json": [],
        "target_count": 0,
        "attempt_count": 0,
        "reason": reason,
        "created_at": _iso(now),
        "updated_at": _iso(now),
    }
    try:
        created_row = flow_db.insert_opportunity(row)
    except sqlite3.IntegrityError:
        created_row = flow_db.get_opportunity_for(user, variant_id) or row
        return created_row, False
    if status == "PENDING":
        _enqueue_forward_task(created_row, now=now)
    if ledger is not None:
        flow_db.update_receipt(
            user,
            variant_id,
            natural_opportunity_id=str(created_row["opportunity_id"]),
            natural_opportunity_status=str(created_row["status"]),
        )
    return created_row, True


def _process_delivery_row(
    delivery_row: Mapping[str, Any], *, now: datetime, source: str = "sync"
) -> Dict[str, Any]:
    """Record one new delivery in the ledger and maybe schedule one natural opportunity."""
    delivery_id = str(delivery_row.get("delivery_id") or "")
    variant_id = str(delivery_row.get("variant_id") or "")
    user = normalize_identity(delivery_row.get("to_player_id"))
    delivered_at = _iso(_parse_dt(delivery_row.get("delivered_at")) or now)
    ledger = _upsert_receipt_for_delivery(delivery_row, now=now)
    variant = news_db.get_variant(variant_id)
    opportunity = None
    opportunity_created = False
    is_first = str(ledger.get("first_delivery_id") or "") == delivery_id
    decision = classify_delivery(
        delivery_reason=delivery_row.get("delivery_reason"),
        from_actor=delivery_row.get("from_actor_id"),
        to_player=user,
        variant_id=variant_id,
    )
    if variant is not None and natural_seed_allowed(decision):
        # Eligible exposure (paid/subscribed/natural/system/business) may open
        # a natural opportunity even when an earlier unread stranger receipt
        # existed; the effective exposure row is this delivery.
        opportunity, opportunity_created = _ensure_natural_opportunity(
            variant, dict(delivery_row), now=now
        )
    elif variant is not None:
        # Duplicate arrival: no new opportunity; keep the ledger link/status in sync.
        existing = flow_db.get_opportunity_for(user, variant_id)
        if existing is not None:
            flow_db.update_receipt(
                user,
                variant_id,
                natural_opportunity_id=str(existing["opportunity_id"]),
                natural_opportunity_status=str(existing["status"]),
            )
            opportunity = existing
    return {
        "delivery_id": delivery_id,
        "variant_id": variant_id,
        "to_user": user,
        "is_first": is_first,
        "mention_count": int(ledger.get("mention_count") or 0),
        "opportunity_id": str(opportunity["opportunity_id"]) if opportunity else None,
        "opportunity_status": str(opportunity["status"]) if opportunity else None,
        "opportunity_created": opportunity_created,
        "source": source,
    }


def ensure_natural_after_read(
    user_id: str, variant_ids: Iterable[str], *, now: Any = None
) -> Dict[str, Any]:
    """Open a natural opportunity after a stranger private submission is read.

    Design 28: an unsolicited private delivery is not a natural seed by itself;
    once the recipient actually reads it in a bounded cycle, the read exposure
    may seed natural propagation (still bound to the source root's 180s window
    and all existing privacy/depth/edge rules).  Idempotent; bounded by input.
    """
    now_dt = _now(now)
    user = normalize_identity(user_id)
    created: List[str] = []
    skipped: List[str] = []
    if not user:
        return {"created": [], "skipped": []}
    flow_db.ensure_schema()
    for raw_variant in list(variant_ids or [])[:20]:
        variant_id = str(raw_variant or "")
        if not variant_id:
            continue
        variant = news_db.get_variant(variant_id)
        ledger = flow_db.get_receipt(user, variant_id)
        if variant is None or ledger is None:
            skipped.append(variant_id)
            continue
        if flow_db.get_opportunity_for(user, variant_id) is not None:
            skipped.append(variant_id)
            continue
        if not str(ledger.get("first_read_at") or ""):
            skipped.append(variant_id)
            continue
        first_delivery_id = str(ledger.get("first_delivery_id") or "")
        row = _delivery_row(first_delivery_id) if first_delivery_id else None
        if row is None:
            row = {
                "delivery_id": first_delivery_id,
                "variant_id": variant_id,
                "to_player_id": user,
                "from_actor_id": ledger.get("first_from_actor") or "",
                "delivery_reason": "MANUAL_FORWARD",
                "delivered_at": _iso(now_dt),
            }
        else:
            row = dict(row)
            row["delivered_at"] = _iso(now_dt)
        try:
            opportunity, was_created = _ensure_natural_opportunity(
                variant, row, now=now_dt
            )
            if was_created:
                created.append(variant_id)
            else:
                skipped.append(variant_id)
        except Exception:  # noqa: BLE001 - read must not fail because of seed hook
            _LOG.exception(
                "news_flow_natural: natural seed after read failed for %s", variant_id
            )
            skipped.append(variant_id)
    return {"created": created, "skipped": skipped}


def _schema_ready_readonly() -> bool:
    try:
        return bool(flow_db.schema_status().get("schema_ready"))
    except Exception:
        return False


def on_delivery_recorded(
    *,
    delivery_event: Any = None,
    receipt: Any = None,
    now: Any = None,
    **kwargs: Any,
) -> Optional[Dict[str, Any]]:
    """Time-core delivery hook: import one new delivery into receipt/opportunity state.

    Best-effort by contract; a failure is logged and ``sync_new_deliveries``
    catches the row up on the next tick.  Never raises to the delivery path.
    """
    try:
        payload: Dict[str, Any] = {}
        if delivery_event is not None:
            raw_payload = getattr(delivery_event, "payload", None)
            if isinstance(raw_payload, Mapping):
                payload.update(dict(raw_payload))
            elif isinstance(delivery_event, Mapping):
                payload.update(dict(delivery_event.get("payload") or {}))
        if isinstance(receipt, Mapping):
            payload.update({k: v for k, v in receipt.items() if k in {
                "delivery_id", "variant_id", "to_player_id", "to_user", "delivered_at",
                "delivery_reason", "from_actor_id", "visibility_level", "card_id",
            }})
        payload.update({k: v for k, v in kwargs.items() if k in {
            "delivery_id", "variant_id", "to_player_id", "to_user", "delivered_at",
            "delivery_reason", "from_actor_id", "visibility_level", "card_id",
        }})
        delivery_id = str(payload.get("delivery_id") or "")
        if not delivery_id:
            return None
        if not _schema_ready_readonly():
            return None
        now_dt = _now(now)
        row = _delivery_row(delivery_id)
        if row is None:
            return None
        with transaction():
            if flow_db.is_delivery_seen(delivery_id):
                return {"delivery_id": delivery_id, "already_seen": True}
            flow_db.mark_delivery_seen(
                delivery_id=delivery_id,
                variant_id=str(row.get("variant_id") or ""),
                to_user=normalize_identity(row.get("to_player_id")),
                delivered_at=str(row.get("delivered_at") or ""),
                seen_at=_iso(now_dt),
            )
            result = _process_delivery_row(row, now=now_dt, source="hook")
        return result
    except Exception:  # noqa: BLE001 - hook must never break a delivery
        _LOG.exception("news_propagation: on_delivery_recorded failed; sync will retry")
        return None


def on_broadcast_recorded(
    *,
    broadcast_event: Any = None,
    delivered_count: int = 0,
    now: Any = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Time-core broadcast hook: catch up recipients written by the broadcast."""
    try:
        if not _schema_ready_readonly():
            return {"scanned": 0, "skipped": "schema_not_ready"}
        return sync_new_deliveries(now=now, limit=500)
    except Exception:  # noqa: BLE001 - hook must never break a broadcast
        _LOG.exception("news_propagation: on_broadcast_recorded failed; sync will retry")
        return {"scanned": 0, "error": "hook_failed"}


def on_tick(*, now: Any = None, **kwargs: Any) -> Dict[str, Any]:
    """Time-core tick hook: catch up unseen deliveries before due processing."""
    try:
        if not _schema_ready_readonly():
            return {"scanned": 0, "skipped": "schema_not_ready"}
        now_dt = _now(now)
        synced = sync_new_deliveries(now_dt, limit=500)
        reconciled = reconcile_pending(now_dt)
        return {**synced, "reconciled": reconciled}
    except Exception:  # noqa: BLE001
        _LOG.exception("news_propagation: on_tick sync failed")
        return {"scanned": 0, "error": "hook_failed"}


def sync_new_deliveries(now: Any = None, *, limit: int = 500) -> Dict[str, Any]:
    """Import unseen ``news_deliveries`` rows into receipt/opportunity state.

    Idempotent and safe to call before/after tick; returns counters only (no
    content).  Each row is processed in its own transaction with the seen marker
    so a crash rolls back both.
    """
    flow_db.ensure_schema()
    now_dt = _now(now)
    rows = flow_db.unseen_deliveries(limit=max(1, int(limit)))
    outcome = {
        "now": _iso(now_dt),
        "scanned": 0,
        "first_receipts": 0,
        "mentions": 0,
        "opportunities_created": 0,
        "pending": 0,
        "skipped": 0,
        "expired": 0,
        "errors": 0,
        "skipped_reasons": {},
    }
    for row in rows:
        delivery_id = str(row.get("delivery_id") or "")
        if not delivery_id:
            continue
        outcome["scanned"] += 1
        try:
            with transaction():
                if flow_db.is_delivery_seen(delivery_id):
                    continue
                flow_db.mark_delivery_seen(
                    delivery_id=delivery_id,
                    variant_id=str(row.get("variant_id") or ""),
                    to_user=normalize_identity(row.get("to_player_id")),
                    delivered_at=str(row.get("delivered_at") or ""),
                    seen_at=_iso(now_dt),
                )
                result = _process_delivery_row(row, now=now_dt, source="sync")
            if result["is_first"]:
                outcome["first_receipts"] += 1
            else:
                outcome["mentions"] += 1
            if result["opportunity_created"]:
                outcome["opportunities_created"] += 1
            status = str(result.get("opportunity_status") or "")
            if status == "PENDING":
                outcome["pending"] += 1
            elif status in {"SKIPPED", "BLOCKED", "CANCELLED"}:
                outcome["skipped"] += 1
            elif status == "EXPIRED":
                outcome["expired"] += 1
        except Exception:  # noqa: BLE001 - isolate one bad row; unseen row remains for retry
            outcome["errors"] += 1
            _LOG.exception("news_propagation: sync failed for delivery %s", delivery_id)
    return outcome


__all__ = [
    "is_natural_actor",
    "select_natural_targets",
    "sync_new_deliveries",
    "on_delivery_recorded",
    "on_broadcast_recorded",
    "on_tick",
    "ensure_natural_after_read",
]
