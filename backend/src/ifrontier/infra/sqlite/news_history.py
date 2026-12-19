"""Read-only SQL projections for observer history and AI reader memory.

No table is created or modified here and no new schema is introduced: every
function reads the existing delivery, news, event, contract, order and ledger
records, always with an explicit observer/account scope and bounded limits.
The service layer applies permission, observer and time filtering before any
aggregation; this module only fetches the candidate rows.

Safe-by-construction projections never select ``truth_payload_json``,
``risk_roll_json``, delivery plans/candidate pools, other recipients' receipts,
private chat or hidden world-fact candidates.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable, Mapping

from ifrontier.infra.sqlite.db import get_connection

BROADCAST_EVENT_TYPES = ("news.broadcasted", "EventType.NEWS_BROADCASTED")
DELIVERED_EVENT_TYPES = ("news.delivered", "EventType.NEWS_DELIVERED")
CONTRACT_EVENT_LIKE = ("contract.%", "EventType.CONTRACT_%")

_SAFE_VARIANT_SELECT = """
SELECT v.variant_id, v.card_id, v.kind, v.text, v.author_id, v.parent_variant_id,
       v.mutation_depth, v.published_at, v.created_at, v.is_suppressed,
       COALESCE(c.symbols_json, v.symbols_json, '[]') AS symbols_json,
       COALESCE(c.tags_json, v.tags_json, '[]') AS tags_json,
       c.kind AS card_kind, c.publisher_id AS card_publisher_id,
       c.published_at AS card_published_at, c.created_at AS card_created_at,
       c.scheduled_at AS card_scheduled_at
FROM news v LEFT JOIN news c ON c.card_id = v.card_id AND c.variant_id IS NULL
"""


def _json_list(raw: Any) -> list[Any]:
    if isinstance(raw, (list, tuple)):
        return list(raw)
    try:
        parsed = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        parsed = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _rows(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    try:
        return [dict(row) for row in get_connection().execute(sql, params).fetchall()]
    except sqlite3.OperationalError:
        return []


def _marks(items: Iterable[Any]) -> str:
    return ",".join("?" for _ in items)


# ---------------------------------------------------------------------------
# News materials (safe columns only)
# ---------------------------------------------------------------------------


def safe_variant_rows(variant_ids: Iterable[str]) -> list[dict[str, Any]]:
    """Safe reader-visible columns for the given versions (bounded input)."""
    ids = [str(v) for v in dict.fromkeys(variant_ids) if str(v or "").strip()]
    if not ids:
        return []
    rows = _rows(
        f"{_SAFE_VARIANT_SELECT} WHERE v.variant_id IN ({_marks(ids)})",
        tuple(ids),
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        out.append(
            {
                "variant_id": str(row["variant_id"]),
                "card_id": str(row["card_id"] or ""),
                "kind": str(row.get("card_kind") or row.get("kind") or "UNKNOWN").upper(),
                "text": str(row.get("text") or ""),
                "author_id": str(row.get("author_id") or ""),
                "parent_variant_id": (
                    str(row["parent_variant_id"]) if row.get("parent_variant_id") else None
                ),
                "mutation_depth": int(row.get("mutation_depth") or 0),
                "published_at": row.get("published_at") or row.get("created_at") or "",
                "created_at": row.get("created_at") or "",
                "is_suppressed": bool(row.get("is_suppressed")),
                "symbols": [
                    str(sym).upper()
                    for sym in _json_list(row.get("symbols_json"))
                    if str(sym or "").strip()
                ],
                "tags": [str(tag) for tag in _json_list(row.get("tags_json"))],
                "publisher_id": (
                    str(row["card_publisher_id"]) if row.get("card_publisher_id") else None
                ),
                "card_published_at": row.get("card_published_at"),
                "card_created_at": row.get("card_created_at"),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Observer knowledge sources
# ---------------------------------------------------------------------------


def observer_receipt_rows(
    observer: str,
    *,
    start: str | None = None,
    end: str | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Unified receipts for one observer (room-clock ``delivered_at``)."""
    sql = (
        "SELECT receipt_id, plan_id, step_id, card_id, variant_id, user_id, "
        "delivery_id, channel, delivery_reason, visibility_level, selection_source, "
        "produced_at, delivered_at, effective_at FROM news_delivery_receipts "
        "WHERE user_id = ?"
    )
    params: list[Any] = [str(observer)]
    if start is not None:
        sql += " AND delivered_at >= ?"
        params.append(str(start))
    if end is not None:
        sql += " AND delivered_at <= ?"
        params.append(str(end))
    sql += " ORDER BY delivered_at DESC, variant_id DESC LIMIT ?"
    params.append(int(limit))
    return _rows(sql, tuple(params))


def observer_delivery_rows(
    observer: str,
    *,
    start: str | None = None,
    end: str | None = None,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    """Legacy delivery rows for one observer (never other recipients)."""
    sql = (
        "SELECT delivery_id, card_id, variant_id, to_player_id, from_actor_id, "
        "visibility_level, delivery_reason, delivered_at, is_read FROM news_deliveries "
        "WHERE to_player_id = ?"
    )
    params: list[Any] = [str(observer)]
    if start is not None:
        sql += " AND delivered_at >= ?"
        params.append(str(start))
    if end is not None:
        sql += " AND delivered_at <= ?"
        params.append(str(end))
    sql += " ORDER BY delivered_at DESC, variant_id DESC, delivery_id DESC LIMIT ?"
    params.append(int(limit))
    return _rows(sql, tuple(params))


def delivery_event_times(delivery_ids: Iterable[str]) -> dict[str, str]:
    """Map legacy delivery ids to their room-clock ``news.delivered`` time."""
    ids = [str(d) for d in dict.fromkeys(delivery_ids) if str(d or "").strip()]
    if not ids:
        return {}
    rows = _rows(
        "SELECT occurred_at, json_extract(payload_json, '$.delivery_id') AS did "
        f"FROM events WHERE event_type IN ({_marks(DELIVERED_EVENT_TYPES)}) "
        f"AND json_extract(payload_json, '$.delivery_id') IN ({_marks(ids)}) "
        "ORDER BY occurred_at ASC",
        (*DELIVERED_EVENT_TYPES, *ids),
    )
    out: dict[str, str] = {}
    for row in rows:
        did = str(row.get("did") or "")
        if did and did not in out and row.get("occurred_at"):
            out[did] = str(row["occurred_at"])
    return out


def observer_delivery_event_rows(
    observer: str,
    *,
    start: str | None = None,
    end: str | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Room-clock ``news.delivered`` events addressed to one observer.

    Bounded by an optional ``occurred_at`` window; used as a fallback for
    legacy rows whose own timestamp predates the room-clock writer.
    """
    sql = (
        "SELECT occurred_at, payload_json FROM events "
        f"WHERE event_type IN ({_marks(DELIVERED_EVENT_TYPES)}) "
        "AND json_extract(payload_json, '$.to_player_id') = ?"
    )
    params: list[Any] = [*DELIVERED_EVENT_TYPES, str(observer)]
    if start is not None:
        sql += " AND occurred_at >= ?"
        params.append(str(start))
    if end is not None:
        sql += " AND occurred_at <= ?"
        params.append(str(end))
    sql += " ORDER BY occurred_at DESC, rowid DESC LIMIT ?"
    params.append(int(limit))
    rows = _rows(sql, tuple(params))
    out: list[dict[str, Any]] = []
    for row in rows:
        payload = _json_obj(row.get("payload_json"))
        out.append(
            {
                "occurred_at": str(row.get("occurred_at") or ""),
                "delivery_id": str(payload.get("delivery_id") or ""),
                "variant_id": str(payload.get("variant_id") or ""),
                "card_id": str(payload.get("card_id") or ""),
                "from_actor_id": str(payload.get("from_actor_id") or ""),
                "delivery_reason": str(payload.get("delivery_reason") or ""),
                "visibility_level": str(payload.get("visibility_level") or ""),
            }
        )
    return out


def public_broadcast_events(
    *,
    start: str | None = None,
    end: str | None = None,
    limit: int = 1000,
    ascending: bool = True,
) -> list[dict[str, Any]]:
    """Public broadcast events within a window (room-clock ``occurred_at``)."""
    sql = (
        "SELECT event_id, occurred_at, payload_json FROM events "
        f"WHERE event_type IN ({_marks(BROADCAST_EVENT_TYPES)})"
    )
    params: list[Any] = list(BROADCAST_EVENT_TYPES)
    if start is not None:
        sql += " AND occurred_at >= ?"
        params.append(str(start))
    if end is not None:
        sql += " AND occurred_at <= ?"
        params.append(str(end))
    order = "ASC" if ascending else "DESC"
    sql += f" ORDER BY occurred_at {order}, rowid {order} LIMIT ?"
    params.append(int(limit))
    rows = _rows(sql, tuple(params))
    out: list[dict[str, Any]] = []
    for row in rows:
        payload = _json_obj(row.get("payload_json"))
        out.append(
            {
                "event_id": str(row.get("event_id") or ""),
                "occurred_at": str(row.get("occurred_at") or ""),
                "variant_id": str(payload.get("variant_id") or ""),
                "card_id": str(payload.get("card_id") or ""),
                "channel": str(payload.get("channel") or ""),
                "broadcast_id": str(payload.get("broadcast_id") or ""),
                "correlation_id": str(row.get("correlation_id") or ""),
                "delivered_count": int(payload.get("delivered_count") or 0),
            }
        )
    return out


def broadcast_times_by_variant(
    variant_ids: Iterable[str], *, end: str | None = None
) -> dict[str, str]:
    """Earliest public broadcast time for each given version."""
    ids = [str(v) for v in dict.fromkeys(variant_ids) if str(v or "").strip()]
    if not ids:
        return {}
    sql = (
        "SELECT json_extract(payload_json, '$.variant_id') AS vid, "
        "MIN(occurred_at) AS first_at FROM events "
        f"WHERE event_type IN ({_marks(BROADCAST_EVENT_TYPES)}) "
        f"AND json_extract(payload_json, '$.variant_id') IN ({_marks(ids)})"
    )
    params: list[Any] = [*BROADCAST_EVENT_TYPES, *ids]
    if end is not None:
        sql += " AND occurred_at <= ?"
        params.append(str(end))
    sql += " GROUP BY json_extract(payload_json, '$.variant_id')"
    rows = _rows(sql, tuple(params))
    return {
        str(row["vid"]): str(row["first_at"])
        for row in rows
        if row.get("vid") and row.get("first_at")
    }


# ---------------------------------------------------------------------------
# Windowed source-group aggregation (keeps context bounded under repost storms)
# ---------------------------------------------------------------------------

# First time the observer could know each version (receipt / legacy delivery /
# public broadcast), computed over that observer's own records.  ``all_known``
# keeps only (variant_id, ts) so the per-receipt join to ``news`` happens once
# on the small aggregated result.  "New" means the **first** known time falls
# inside the window -- a later duplicate delivery or re-promotion of an
# already-known version never resets it.
_FIRST_KNOWN_CTE = """
WITH all_known AS (
    SELECT r.variant_id AS variant_id, r.delivered_at AS ts
    FROM news_delivery_receipts r
    WHERE r.user_id = ?
    UNION ALL
    SELECT d.variant_id AS variant_id, d.delivered_at AS ts
    FROM news_deliveries d
    WHERE d.to_player_id = ?
    UNION ALL
    SELECT json_extract(e.payload_json, '$.variant_id') AS variant_id,
           e.occurred_at AS ts
    FROM events e
    WHERE e.event_type IN ('news.broadcasted', 'EventType.NEWS_BROADCASTED')
),
firsts AS (
    SELECT variant_id, MIN(ts) AS first_at
    FROM all_known
    WHERE variant_id IS NOT NULL AND variant_id != ''
    GROUP BY variant_id
)
"""


def observer_window_groups(
    observer: str,
    *,
    start: str,
    end: str,
    limit: int = 40,
) -> list[dict[str, Any]]:
    """Source groups with at least one **first-known** version in the window.

    A storm of ten thousand duplicate deliveries of one source yields one row
    with ``variant_count = 1``; an already-known old version re-delivered or
    re-promoted to the same observer does not appear at all.
    """
    sql = (
        _FIRST_KNOWN_CTE
        + "SELECT n.card_id AS card_id, COUNT(*) AS variant_count, "
        "MIN(f.first_at) AS first_at, MAX(f.first_at) AS last_at, COUNT(*) AS mentions "
        "FROM firsts f JOIN news n ON n.variant_id = f.variant_id "
        "WHERE f.first_at >= ? AND f.first_at <= ? "
        "GROUP BY n.card_id ORDER BY last_at DESC, n.card_id DESC LIMIT ?"
    )
    rows = _rows(
        sql,
        (str(observer), str(observer), str(start), str(end), int(limit)),
    )
    for row in rows:
        row["variant_count"] = int(row.get("variant_count") or 0)
        row["mentions"] = int(row.get("mentions") or 0)
    return rows


def observer_window_variants(
    observer: str,
    *,
    start: str,
    end: str,
    card_id: str | None = None,
    newest_limit: int = 24,
    oldest_limit: int = 2,
) -> list[dict[str, Any]]:
    """Versions first known by the observer inside a window (bounded rows)."""
    base = (
        _FIRST_KNOWN_CTE
        + "SELECT n.card_id AS card_id, f.variant_id AS variant_id, "
        "f.first_at AS known_at, f.first_at AS last_at "
        "FROM firsts f JOIN news n ON n.variant_id = f.variant_id "
        "WHERE f.first_at >= ? AND f.first_at <= ?"
    )
    params: list[Any] = [str(observer), str(observer), str(start), str(end)]
    if card_id is not None:
        base += " AND n.card_id = ?"
        params.append(str(card_id))
    newest = _rows(
        base + " ORDER BY f.first_at DESC, f.variant_id DESC LIMIT ?",
        (*params, int(newest_limit)),
    )
    oldest = (
        _rows(
            base + " ORDER BY f.first_at ASC, f.variant_id ASC LIMIT ?",
            (*params, int(oldest_limit)),
        )
        if int(oldest_limit) > 0
        else []
    )
    merged: dict[str, dict[str, Any]] = {}
    for row in [*oldest, *newest]:
        merged.setdefault(str(row["variant_id"]), row)
    return sorted(
        merged.values(),
        key=lambda r: (str(r.get("known_at") or ""), str(r.get("variant_id") or "")),
        reverse=True,
    )


def observer_card_known_variants(
    observer: str,
    *,
    end: str,
    card_id: str | None = None,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Newest versions the observer already knew by ``end``.

    With ``card_id=None`` this is the bounded "newest known" snapshot used by
    the change selector to split first-known-in-window (new) from earlier
    known versions (conflict context); with a card it supplies prior versions
    of one source.
    """
    sql = (
        _FIRST_KNOWN_CTE
        + "SELECT n.card_id AS card_id, f.variant_id AS variant_id, "
        "f.first_at AS known_at, f.first_at AS last_at "
        "FROM firsts f JOIN news n ON n.variant_id = f.variant_id "
        "WHERE f.first_at <= ?"
    )
    params: list[Any] = [str(observer), str(observer), str(end)]
    if card_id is not None:
        sql += " AND n.card_id = ?"
        params.append(str(card_id))
    sql += " ORDER BY f.first_at DESC, f.variant_id DESC LIMIT ?"
    return _rows(sql, (*params, int(limit)))


def observer_material_meta(
    observer: str, variant_ids: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """Per-version receipt/delivery metadata for one observer (bounded input)."""
    ids = [str(v) for v in dict.fromkeys(variant_ids) if str(v or "").strip()]
    if not ids:
        return {}
    out: dict[str, dict[str, Any]] = {}
    rows = _rows(
        "SELECT variant_id, MIN(delivered_at) AS min_delivered_at, "
        "MAX(effective_at) AS max_effective_at, MIN(delivery_reason) AS delivery_reason, "
        "MIN(channel) AS channel, MIN(visibility_level) AS visibility_level "
        "FROM news_delivery_receipts "
        f"WHERE user_id = ? AND variant_id IN ({_marks(ids)}) GROUP BY variant_id",
        (str(observer), *ids),
    )
    for row in rows:
        vid = str(row["variant_id"])
        out[vid] = {
            "receipt_delivered_at": row.get("min_delivered_at"),
            "receipt_effective_at": row.get("max_effective_at"),
            "delivery_reason": row.get("delivery_reason") or "",
            "channel": row.get("channel") or "",
            "visibility_level": row.get("visibility_level") or "",
        }
    rows = _rows(
        "SELECT variant_id, MIN(delivered_at) AS min_delivered_at, "
        "MIN(delivery_reason) AS delivery_reason, MIN(from_actor_id) AS from_actor_id "
        "FROM news_deliveries "
        f"WHERE to_player_id = ? AND variant_id IN ({_marks(ids)}) GROUP BY variant_id",
        (str(observer), *ids),
    )
    for row in rows:
        vid = str(row["variant_id"])
        entry = out.setdefault(vid, {})
        entry["delivery_row_delivered_at"] = row.get("min_delivered_at")
        entry["delivery_reason"] = entry.get("delivery_reason") or row.get("delivery_reason") or ""
        entry["from_actor_id"] = row.get("from_actor_id") or ""
    return out


# ---------------------------------------------------------------------------
# Personal experiences: contracts, contract events, trades, orders, positions
# ---------------------------------------------------------------------------


def observer_contracts(observer: str, *, limit: int = 100) -> list[dict[str, Any]]:
    """Contracts in which the observer is a party/signatory/creator."""
    try:
        from ifrontier.infra.sqlite import contracts as contracts_db

        records = contracts_db.list_contracts_for_player(str(observer), limit=int(limit))
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for record in records:
        out.append(
            {
                "contract_id": str(record.contract_id),
                "kind": str(record.kind),
                "title": str(record.title),
                "status": str(record.status),
                "created_at": str(record.created_at),
                "updated_at": str(record.updated_at),
                "parties": _json_list(record.parties_json),
                "required_signers": _json_list(record.required_signers_json),
                "signed_parties": _json_list(record.signed_parties_json),
                "creator_id": record.creator_id,
                "terms": _json_obj(record.terms_json),
                "activated_at": getattr(record, "activated_at", None),
                "status_changed_at": getattr(record, "status_changed_at", None),
            }
        )
    return out


def contract_events(
    contract_ids: Iterable[str], *, limit: int = 200
) -> list[dict[str, Any]]:
    """Lifecycle events of the observer's own contracts (bounded by ids)."""
    ids = [str(c) for c in dict.fromkeys(contract_ids) if str(c or "").strip()]
    if not ids:
        return []
    rows = _rows(
        "SELECT event_id, event_type, occurred_at, correlation_id, payload_json, contract_id "
        f"FROM events WHERE contract_id IN ({_marks(ids)}) "
        f"AND (event_type LIKE ? OR event_type LIKE ?) "
        "ORDER BY occurred_at DESC, rowid DESC LIMIT ?",
        (*ids, *CONTRACT_EVENT_LIKE, int(limit)),
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        out.append(
            {
                "event_id": str(row.get("event_id") or ""),
                "event_type": str(row.get("event_type") or ""),
                "occurred_at": str(row.get("occurred_at") or ""),
                "contract_id": str(row.get("contract_id") or ""),
                "payload": _json_obj(row.get("payload_json")),
            }
        )
    return out


def observer_ledger_rows(
    account_id: str,
    *,
    end: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Own ledger entries joined to their event/trade print (bounded)."""
    sql = (
        "SELECT le.entry_id, le.account_id, le.asset_type, le.symbol, le.delta, "
        "le.event_id, le.created_at, e.event_type, e.occurred_at, "
        "e.payload_json AS event_payload_json, mt.price AS trade_price, "
        "mt.quantity AS trade_quantity, mt.trade_id AS trade_id "
        "FROM ledger_entries le "
        "LEFT JOIN events e ON e.event_id = le.event_id "
        "LEFT JOIN market_trades mt ON mt.event_id = le.event_id "
        "WHERE le.account_id = ?"
    )
    params: list[Any] = [str(account_id)]
    if end is not None:
        sql += " AND le.created_at <= ?"
        params.append(str(end))
    sql += " ORDER BY le.created_at DESC, le.entry_id DESC LIMIT ?"
    params.append(int(limit))
    rows = _rows(sql, tuple(params))
    for row in rows:
        row["event_payload"] = _json_obj(row.pop("event_payload_json", None))
    return rows


def observer_open_orders(account_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
    rows = _rows(
        "SELECT order_id, account_id, symbol, side, order_type, price, "
        "quantity_remaining, status, created_at FROM orders "
        "WHERE account_id = ? AND status IN ('OPEN', 'PARTIAL_FILLED') "
        "ORDER BY created_at DESC, order_id DESC LIMIT ?",
        (str(account_id), int(limit)),
    )
    for row in rows:
        row["price"] = float(row.get("price") or 0.0)
        row["quantity_remaining"] = float(row.get("quantity_remaining") or 0.0)
    return rows


def observer_positions(account_id: str) -> dict[str, float]:
    rows = _rows(
        "SELECT symbol, quantity FROM positions WHERE account_id = ?",
        (str(account_id),),
    )
    out: dict[str, float] = {}
    for row in rows:
        try:
            qty = float(row.get("quantity") or 0.0)
        except (TypeError, ValueError):
            qty = 0.0
        if abs(qty) > 1e-12:
            out[str(row["symbol"]).upper()] = qty
    return out


# ---------------------------------------------------------------------------
# Public company disclosures (public projection only; never internal facts)
# ---------------------------------------------------------------------------


def company_disclosure_rows(
    symbols: Iterable[str] | None = None,
    *,
    as_of: str | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Approved public company disclosures, optionally bounded by symbol."""
    try:
        from ifrontier.infra.sqlite import companies as companies_db
    except Exception:
        return []
    wanted = {str(s).strip().upper() for s in (symbols or []) if str(s or "").strip()}
    try:
        if wanted and len(wanted) <= 20:
            rows: list[dict[str, Any]] = []
            for symbol in sorted(wanted):
                rows.extend(companies_db.list_company_disclosure_rows(symbol))
        else:
            rows = companies_db.list_all_company_disclosure_rows()
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        disclosed = str(row.get("disclosed_at") or "")
        if as_of is not None and disclosed and disclosed > str(as_of):
            continue
        if wanted and str(row.get("symbol") or "").upper() not in wanted:
            continue
        out.append(dict(row))
    out.sort(key=lambda r: (str(r.get("disclosed_at") or ""), str(r.get("symbol") or ""), str(r.get("disclosure_id") or "")))
    if limit is not None and len(out) > int(limit):
        out = out[-int(limit):]
    return out


__all__ = [
    "BROADCAST_EVENT_TYPES",
    "DELIVERED_EVENT_TYPES",
    "safe_variant_rows",
    "observer_receipt_rows",
    "observer_delivery_rows",
    "delivery_event_times",
    "observer_delivery_event_rows",
    "public_broadcast_events",
    "broadcast_times_by_variant",
    "observer_contracts",
    "contract_events",
    "observer_ledger_rows",
    "observer_open_orders",
    "observer_positions",
    "company_disclosure_rows",
]
