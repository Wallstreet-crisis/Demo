"""Player-facing read projections for M2-A own receipts and received comparison.

Pure reads over ``news_deliveries`` + ``news`` for the calling player only:
exact-version dedupe, same-source grouping, room-clock arrival order, and
*visible* lineage limited to versions the player actually received.  No DDL,
no writes, no hidden author/truth/patch/unreceived-variant data.  Routes live
in ``app.news_flow_api``; tests/partners may call these functions directly.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services.news_flow_stats import NewsFlowError

GENERIC_NOT_FOUND = "not found or not accessible"


def _iso_dt(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _own_delivery_rows(actor: str, *, card_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """All deliveries to ``actor`` (room-clock ordered); dedupe happens later."""
    sql = (
        "SELECT d.rowid AS _rowid, d.delivery_id, d.variant_id, d.delivered_at, "
        "n.card_id AS card_id "
        "FROM news_deliveries d JOIN news n ON n.variant_id = d.variant_id "
        "WHERE d.to_player_id = ?"
    )
    params: List[Any] = [str(actor)]
    if card_id:
        sql += " AND n.card_id = ?"
        params.append(str(card_id))
    sql += " ORDER BY d.delivered_at ASC, d.rowid ASC LIMIT 5000"
    try:
        rows = news_db.get_connection().execute(sql, tuple(params)).fetchall()
    except Exception:
        return []
    return [dict(row) for row in rows]


def _group_received(rows: Sequence[Mapping[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(str(row.get("variant_id") or ""), []).append(dict(row))
    return grouped


def _ancestors_of(variant_id: str, variant_rows: Mapping[str, Dict[str, Any]]) -> List[str]:
    """Root-first ancestors of ``variant_id`` using the content lineage in ``news``."""
    chain: List[str] = []
    seen = {str(variant_id)}
    cursor = variant_rows.get(str(variant_id))
    for _ in range(128):
        if cursor is None:
            break
        parent_id = str(cursor.get("parent_variant_id") or "").strip()
        if not parent_id or parent_id in seen:
            break
        seen.add(parent_id)
        if parent_id not in variant_rows:
            fetched = news_db.get_variant(parent_id)
            if fetched is None:
                break
            variant_rows[parent_id] = dict(fetched)
        chain.append(parent_id)
        cursor = variant_rows.get(parent_id)
    chain.reverse()
    return chain


def _received_items(
    grouped: Mapping[str, Sequence[Mapping[str, Any]]],
) -> List[Dict[str, Any]]:
    """Project own receipts into safe per-version items (no hidden/received-less data)."""
    received_ids = set(grouped.keys())
    variant_rows: Dict[str, Dict[str, Any]] = {}
    for variant_id in grouped:
        row = news_db.get_variant(str(variant_id))
        if row is not None:
            variant_rows[str(variant_id)] = dict(row)
    items: List[Dict[str, Any]] = []
    for variant_id, rows in grouped.items():
        variant = variant_rows.get(str(variant_id))
        if variant is None or not rows:
            continue
        first = rows[0]
        last = rows[-1]
        first_at = _iso_dt(first.get("delivered_at")) or _iso_dt(first.get("delivered_at"))
        last_at = _iso_dt(last.get("delivered_at")) or first_at
        ancestors = _ancestors_of(str(variant_id), variant_rows)
        visible_ancestors = [anc for anc in ancestors if anc in received_ids]
        direct_parent = str(variant.get("parent_variant_id") or "").strip() or None
        visible_parent = direct_parent if direct_parent in received_ids else None
        root_id = ancestors[0] if ancestors else str(variant_id)
        visible_root = root_id if root_id in received_ids else None
        depth = int(variant.get("mutation_depth") or 0)
        items.append(
            {
                "variant_id": str(variant_id),
                "card_id": str(variant.get("card_id") or ""),
                "text": str(variant.get("text") or ""),
                "first_delivered_at": _iso(first_at) if first_at is not None else None,
                "last_delivered_at": _iso(last_at) if last_at is not None else None,
                "mention_count": len(rows),
                "mutation_depth": depth,
                "is_rewritten": depth > 0,
                "visible_parent_variant_id": visible_parent,
                "visible_ancestors": visible_ancestors,
                "visible_lineage": [*visible_ancestors, str(variant_id)],
                "visible_root_variant_id": visible_root,
                "_first_sort": first_at.timestamp() if first_at is not None else 0.0,
                "_last_sort": last_at.timestamp() if last_at is not None else 0.0,
            }
        )
    return items


def _strip_sort(item: Mapping[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in item.items() if not str(key).startswith("_")}


def _group_payload(items: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    by_card: Dict[str, List[Mapping[str, Any]]] = {}
    for item in items:
        by_card.setdefault(str(item.get("card_id") or ""), []).append(item)
    groups: List[Dict[str, Any]] = []
    for card_id, members in by_card.items():
        ordered = sorted(members, key=lambda it: (it["_first_sort"], str(it["variant_id"])))
        projected = []
        for index, item in enumerate(ordered, start=1):
            view = _strip_sort(item)
            view["arrival_order"] = index
            projected.append(view)
        first_at = min(float(it["_first_sort"]) for it in ordered)
        last_at = max(float(it["_last_sort"]) for it in ordered)
        texts = {str(it.get("text") or "") for it in ordered}
        groups.append(
            {
                "source_group": card_id,
                "card_id": card_id,
                "variant_count": len(projected),
                "variant_ids": [it["variant_id"] for it in projected],
                "first_delivered_at": _iso(datetime.fromtimestamp(first_at, tz=timezone.utc)),
                "last_delivered_at": _iso(datetime.fromtimestamp(last_at, tz=timezone.utc)),
                "has_multiple_versions": len(projected) > 1,
                "has_conflict": len(texts) > 1,
                "variants": projected,
            }
        )
    groups.sort(key=lambda g: (str(g["last_delivered_at"]), str(g["source_group"])), reverse=True)
    return groups


def received_payload(actor: str, *, limit: int = 100) -> Dict[str, Any]:
    """Own invoices: exact-version dedupe + same-source grouping, no hidden data."""
    actor_norm = str(actor or "").strip().lower()
    row_limit = max(1, min(200, int(limit)))
    rows = _own_delivery_rows(actor_norm)
    grouped = _group_received(rows)
    items = _received_items(grouped)
    items.sort(key=lambda it: (it["_first_sort"], str(it["variant_id"])), reverse=True)
    limited = items[:row_limit]
    groups = _group_payload(limited)
    flat = []
    arrival_by_group: Dict[str, Dict[str, int]] = {}
    for group in groups:
        arrival_by_group[group["card_id"]] = {
            str(v["variant_id"]): int(v["arrival_order"]) for v in group["variants"]
        }
    for item in sorted(limited, key=lambda it: (it["_last_sort"], str(it["variant_id"])), reverse=True):
        view = _strip_sort(item)
        key = str(item.get("card_id") or "")
        view["arrival_order"] = arrival_by_group.get(key, {}).get(str(item["variant_id"]), 1)
        flat.append(view)
    return {
        "ok": True,
        "schema": "news_flow.received.v1",
        "view": "OWN_RECEIPTS",
        "actor_id": actor_norm,
        "deduplicated": True,
        "count": len(flat),
        "group_count": len(groups),
        "items": flat,
        "groups": groups,
    }


def _relation(item_id: str, anchor_id: str, ancestors_by_id: Mapping[str, Sequence[str]]) -> str:
    if item_id == anchor_id:
        return "same_version"
    if item_id in set(ancestors_by_id.get(anchor_id, ())):
        return "ancestor_of_anchor"
    if anchor_id in set(ancestors_by_id.get(item_id, ())):
        return "descendant_of_anchor"
    return "same_source"


def compare_payload(
    actor: str, *, card_id: Optional[str] = None, variant_id: Optional[str] = None
) -> Dict[str, Any]:
    """Own received same-source versions ordered by arrival, with visible lineage.

    ``variant_id`` must itself be one of the caller's received versions; an
    unreceived/unknown id gets the same generic 404 and never confirms that it
    shares a source with anything the caller holds.  Passing only ``card_id``
    returns the caller's received versions on that card (empty when none).
    """
    actor_norm = str(actor or "").strip().lower()
    card = str(card_id or "").strip() or None
    anchor_id = str(variant_id or "").strip() or None
    if not card and not anchor_id:
        raise NewsFlowError("card_id or variant_id is required", status_code=400, code="CARD_OR_VARIANT_REQUIRED")
    if anchor_id:
        anchor_variant = news_db.get_variant(anchor_id)
        if anchor_variant is None:
            raise NewsFlowError("variant not found or not accessible", status_code=404, code="VARIANT_NOT_ACCESSIBLE")
        anchor_received = _own_delivery_rows(actor_norm, card_id=str(anchor_variant.get("card_id") or ""))
        if not any(str(r.get("variant_id")) == anchor_id for r in anchor_received):
            raise NewsFlowError("variant not found or not accessible", status_code=404, code="VARIANT_NOT_ACCESSIBLE")
        actual_card = str(anchor_variant.get("card_id") or "")
        if card and card != actual_card:
            raise NewsFlowError("variant not found or not accessible", status_code=404, code="VARIANT_NOT_ACCESSIBLE")
        card = actual_card
    rows = _own_delivery_rows(actor_norm, card_id=card)
    grouped = _group_received(rows)
    items = _received_items(grouped)
    ordered = sorted(items, key=lambda it: (it["_first_sort"], str(it["variant_id"])))
    variant_rows: Dict[str, Dict[str, Any]] = {}
    for variant_id_key in grouped:
        row = news_db.get_variant(str(variant_id_key))
        if row is not None:
            variant_rows[str(variant_id_key)] = dict(row)
    ancestors_by_id: Dict[str, List[str]] = {}
    for item in ordered:
        ancestors_by_id[str(item["variant_id"])] = _ancestors_of(str(item["variant_id"]), variant_rows)
    anchor_item = next((it for it in ordered if str(it["variant_id"]) == anchor_id), None) if anchor_id else None
    variants: List[Dict[str, Any]] = []
    for index, item in enumerate(ordered, start=1):
        view = _strip_sort(item)
        view["arrival_order"] = index
        if anchor_item is not None:
            gap = 0.0
            if item["_first_sort"] and anchor_item["_first_sort"]:
                gap = round(float(item["_first_sort"]) - float(anchor_item["_first_sort"]), 3)
            view["first_arrival_gap_seconds"] = gap
            view["arrived_before_anchor"] = gap < 0
            view["arrived_after_anchor"] = gap > 0
            view["text_differs_from_anchor"] = str(item.get("text") or "") != str(anchor_item.get("text") or "")
            view["relation_to_anchor"] = _relation(
                str(item["variant_id"]), str(anchor_id), ancestors_by_id
            )
        variants.append(view)
    texts = {str(it.get("text") or "") for it in variants}
    first_at = min((float(it["_first_sort"]) for it in ordered), default=None)
    last_at = max((float(it["_first_sort"]) for it in ordered), default=None)
    response: Dict[str, Any] = {
        "ok": True,
        "schema": "news_flow.compare.v1",
        "view": "RECEIVED_COMPARISON",
        "actor_id": actor_norm,
        "card_id": card,
        "source_group": card,
        "anchor_variant_id": anchor_id,
        "received_count": len(variants),
        "has_multiple_versions": len(variants) > 1,
        "has_conflict": len(texts) > 1,
        "first_received_at": _iso(datetime.fromtimestamp(first_at, tz=timezone.utc)) if first_at is not None else None,
        "latest_first_received_at": _iso(datetime.fromtimestamp(last_at, tz=timezone.utc)) if last_at is not None else None,
        "first_to_last_arrival_seconds": round(float(last_at) - float(first_at), 3) if first_at is not None and last_at is not None else None,
        "variants": variants,
    }
    return response


__all__ = ["GENERIC_NOT_FOUND", "received_payload", "compare_payload"]
