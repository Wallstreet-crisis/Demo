"""Unified intelligence-delivery boundary: public facade and observer reads.

Authoring format/registration lives in :mod:`news_delivery_spec`; recipient
selection and execution live in :mod:`news_delivery_runner`; this module
re-exports the stable public surface and owns the observer-scoped read model
(``get_plan_timeline``, ``list_observer_receipts``, ``observer_can_read_variant``).
The production tick calls :func:`advance_deliveries`; templates carry the plan
under ``success_criteria.delivery_plan``.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_delivery as nd_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services.news_delivery_runner import advance_deliveries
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
    _broadcast_events,
    _is_trusted_observer,
    _iso,
    _optional_time,
    _parse_stored,
    broadcast_correlation_id,
    delivery_correlation_id,
    ensure_embedded_plans,
    legacy_delivery_suppressed,
    register_plan,
    register_plan_from_card,
)

# --- Read-side visibility / timeline ------------------------------------------


def observer_can_read_variant(
    observer: str | None, variant_id: str, *, as_of: datetime | str | None = None
) -> bool:
    """Whether ``observer`` may read a version at the cutoff.

    Public = the exact version was broadcast; private = the observer has an
    actual plan receipt, a legacy delivery row, is the version author or the
    card publisher/owner.  Nothing about other recipients or hidden candidate
    pools is exposed.
    """
    if _is_trusted_observer(observer):
        return True
    obs = str(observer or "").strip()
    if not obs:
        return False
    when = _optional_time(as_of, name="as_of") if as_of is not None else None
    try:
        variant = news_db.get_variant(str(variant_id))
    except Exception:
        variant = None
    if not variant:
        return False
    for dt, data in _broadcast_events(variant_id=str(variant_id)):
        if when is None or dt <= when:
            return True
    for receipt in nd_db.list_receipts(user_id=obs, variant_id=str(variant_id)):
        delivered = _parse_stored(receipt.get("delivered_at"))
        if when is None or (delivered is not None and delivered <= when):
            return True
    try:
        rows = get_connection().execute(
            "SELECT delivered_at FROM news_deliveries WHERE variant_id = ? AND to_player_id = ?",
            (str(variant_id), obs),
        ).fetchall()
        for row in rows:
            dt = _parse_stored(row["delivered_at"])
            if when is None or (dt is not None and dt <= when):
                return True
    except sqlite3.OperationalError:
        pass
    if str(variant.get("author_id") or "") == obs:
        return True
    card = None
    try:
        card = news_db.get_main_card(str(variant.get("card_id") or ""))
    except Exception:
        card = None
    if card is not None and str(card.publisher_id or "") == obs:
        return True
    try:
        if str(news_db.get_card_owner(str(variant.get("card_id") or "")) or "") == obs:
            return True
    except Exception:
        pass
    return False


def list_observer_receipts(
    observer: str, *, as_of: datetime | str | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    """Actual receipts of one observer at a cutoff (own view only)."""
    when = _optional_time(as_of, name="as_of") if as_of is not None else None
    rows = nd_db.list_receipts(user_id=str(observer))
    visible = []
    for row in rows:
        delivered = _parse_stored(row.get("delivered_at"))
        if when is not None and (delivered is None or delivered > when):
            continue
        visible.append(
            {
                "plan_id": row["plan_id"],
                "step_id": row["step_id"],
                "card_id": row["card_id"],
                "variant_id": row["variant_id"],
                "delivery_id": row["delivery_id"],
                "delivery_reason": row["delivery_reason"],
                "channel": row["channel"],
                "visibility_level": row["visibility_level"],
                "delivered_at": row["delivered_at"],
                "effective_at": row["effective_at"],
                "produced_at": row.get("produced_at"),
            }
        )
        if len(visible) >= int(limit):
            break
    return visible


def get_plan_timeline(
    plan_id: str,
    *,
    observer: str | None = None,
    as_of: datetime | str | None = None,
) -> dict[str, Any]:
    """Plan timeline with host/observer scoping.

    Trusted host callers (``observer`` omitted or ``host:``/``system:``) get
    candidate pools, shortfall reasons, decisions and every receipt.  Any other
    observer gets only their own receipts and steps already public at ``as_of``;
    hidden audiences, other recipients and shortfall internals are withheld.
    """
    plan_row = nd_db.get_plan(str(plan_id))
    if plan_row is None:
        raise NewsDeliveryNotFoundError(f"plan {plan_id!r} not found")
    when = _optional_time(as_of, name="as_of") if as_of is not None else None
    steps = nd_db.list_steps(str(plan_id))
    receipts = nd_db.list_receipts(plan_id=str(plan_id))
    trusted = _is_trusted_observer(observer)
    base = {
        "plan_id": plan_row["plan_id"],
        "story_key": plan_row["story_key"],
        "owner_card_id": plan_row["owner_card_id"],
        "t0": plan_row.get("t0"),
        "as_of": _iso(when) if when is not None else None,
    }
    if trusted:
        out_steps = []
        for step in steps:
            step_receipts = [r for r in receipts if r["step_id"] == step["step_id"]]
            if when is not None:
                step_receipts = [
                    r for r in step_receipts
                    if (_parse_stored(r.get("delivered_at")) or when) <= when
                ]
            produced = _parse_stored(step.get("produced_at"))
            if when is not None and produced is not None and produced > when:
                continue
            out_steps.append(
                {
                    "step_id": step["step_id"],
                    "target_card_id": step["target_card_id"],
                    "version": step["version_role"],
                    "channel": step["channel"],
                    "status": step["status"],
                    "reason": step.get("reason"),
                    "variant_id": step.get("variant_id"),
                    "produced_at": step.get("produced_at"),
                    "delivered_at": step.get("delivered_at"),
                    "effective_at": step.get("effective_at"),
                    "published_at": step.get("published_at"),
                    "delivered_count": step["delivered_count"],
                    "shortfall": step["shortfall"],
                    "decision": step.get("decision") or {},
                    "receipts": [
                        {
                            "user_id": r["user_id"],
                            "delivery_id": r["delivery_id"],
                            "delivery_reason": r["delivery_reason"],
                            "selection_source": r.get("selection_source"),
                            "is_new": r.get("is_new"),
                            "delivered_at": r["delivered_at"],
                            "effective_at": r["effective_at"],
                        }
                        for r in step_receipts
                    ],
                }
            )
        return {
            **base,
            "view": "host",
            "status": plan_row["status"],
            "abort_if": plan_row.get("abort_if") or [],
            "steps": out_steps,
            "receipts": [
                r for r in receipts
                if when is None or (_parse_stored(r.get("delivered_at")) or when) <= when
            ],
        }
    obs = str(observer).strip()
    own_receipts = [
        r for r in receipts
        if r["user_id"] == obs
        and (when is None or (_parse_stored(r.get("delivered_at")) or when) <= when)
    ]
    by_step: dict[str, list[dict[str, Any]]] = {}
    for receipt in own_receipts:
        by_step.setdefault(str(receipt["step_id"]), []).append(receipt)
    public_steps: list[dict[str, Any]] = []
    for step in steps:
        published = _parse_stored(step.get("published_at"))
        is_public = published is not None and (when is None or published <= when)
        if not is_public and step["step_id"] not in by_step:
            continue
        entry: dict[str, Any] = {
            "step_id": step["step_id"],
            "target_card_id": step["target_card_id"],
            "channel": step["channel"],
            "status": "PUBLISHED" if is_public else "DELIVERED",
            "produced_at": step.get("produced_at"),
            "delivered_at": step.get("delivered_at") if is_public else None,
            "effective_at": step.get("effective_at") if is_public else None,
            "published_at": step.get("published_at") if is_public else None,
            "variant_id": step.get("variant_id") if is_public else None,
        }
        if step["step_id"] in by_step:
            entry["own_receipts"] = [
                {
                    "variant_id": r["variant_id"],
                    "delivery_id": r["delivery_id"],
                    "delivery_reason": r["delivery_reason"],
                    "delivered_at": r["delivered_at"],
                    "effective_at": r["effective_at"],
                    "produced_at": r.get("produced_at"),
                }
                for r in by_step[step["step_id"]]
            ]
        public_steps.append(entry)
    return {
        **base,
        "view": "observer",
        "observer": obs,
        "steps": public_steps,
    }
