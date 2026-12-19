"""Shared read-model core for observer history (items, state, cursor, page).

This module is the facade: ``get_current_view``/``get_changes``/
``list_history``/``get_known_at`` live in :mod:`news_history_views`, and the
public chronicle / personal review / offline summary live in
:mod:`news_history_chronicle` (both re-exported lazily below).
"""
from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from ifrontier.infra.sqlite import news_history as hist_db
from ifrontier.services import news_lifecycle as lifecycle
from ifrontier.services.game_time import parse_time_utc

MAX_PAGE = 100
DEFAULT_PAGE = 20
_REPORT_RELATIONS = {"REPORTS", "CORRECTS", "RETRACTS", "CONTRADICTS"}

StateLabel = {
    "active": "仍有效",
    "ended": "后来结束",
    "retracted": "后来撤回/误报",
    "reported": "有公开报道",
    "contested": "存在相反说法",
}


class HistoryError(ValueError):
    """Base error for invalid history read requests."""


class HistoryValidationError(HistoryError):
    """Malformed cursor / cutoff / filter (HTTP 400)."""


class HistoryNotFoundError(HistoryError):
    """Target not visible to this observer (HTTP 404, no existence oracle)."""


def _now(now: datetime | str | None = None) -> datetime:
    return lifecycle.resolve_now(now)


def _dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        return parse_time_utc(value, name="timestamp")
    except (TypeError, ValueError):
        return None


def _iso(value: datetime | str | None) -> str | None:
    dt = value if isinstance(value, datetime) else _dt(value)
    return dt.astimezone(timezone.utc).isoformat() if dt is not None else None


def _short(text: Any, limit: int = 80) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)] + "…"


def _symbols_from_scope(scope: Any, subject: Any = None) -> list[str]:
    symbols: set[str] = set()
    for item in [*(scope or []), subject]:
        if not isinstance(item, str) or not item:
            continue
        if item.startswith("company:"):
            suffix = item[len("company:") :].strip().upper()
            if suffix:
                symbols.add(suffix)
        elif item.startswith(("port:", "world:", "bank:", "person:", "contract:")):
            continue
        elif item.replace("_", "").replace("-", "").isalnum() and item.upper() == item:
            symbols.add(item.upper())
    return sorted(symbols)


# ---------------------------------------------------------------------------
# Stable keyset cursor
# ---------------------------------------------------------------------------


def encode_cursor(scope: str, ts: str, item_id: str) -> str:
    payload = {"v": 1, "s": str(scope), "t": str(ts), "i": str(item_id)}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(token: str | None, *, scope: str) -> tuple[str, str] | None:
    if token is None or str(token).strip() == "":
        return None
    try:
        padded = str(token).strip() + "=" * (-len(str(token).strip()) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HistoryValidationError("invalid cursor") from exc
    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise HistoryValidationError("invalid cursor")
    if str(payload.get("s") or "") != str(scope):
        raise HistoryValidationError("cursor does not belong to this view")
    ts, item_id = str(payload.get("t") or ""), str(payload.get("i") or "")
    if not ts or not item_id:
        raise HistoryValidationError("invalid cursor")
    return ts, item_id


def _sort_items(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    for item in items:
        if not item.get("ts") or not item.get("item_id"):
            continue
        key = str(item["item_id"])
        prior = unique.get(key)
        if prior is None:
            unique[key] = item
        else:
            # Keep the earliest visibility time for the same item (idempotent
            # re-exposure must not move an item forward in history).
            if str(item.get("ts")) < str(prior.get("ts")):
                unique[key] = item
    return sorted(
        unique.values(),
        key=lambda it: (str(it.get("ts") or ""), str(it.get("item_id") or "")),
        reverse=True,
    )


def _page(
    items: Iterable[dict[str, Any]],
    *,
    limit: int,
    cursor: str | None,
    scope: str,
) -> dict[str, Any]:
    page_size = max(1, min(MAX_PAGE, int(limit or DEFAULT_PAGE)))
    ordered = _sort_items(items)
    marker = decode_cursor(cursor, scope=scope)
    if marker is not None:
        cursor_ts, cursor_id = marker
        ordered = [
            it for it in ordered
            if (str(it.get("ts") or ""), str(it.get("item_id") or "")) < (cursor_ts, cursor_id)
        ]
    page = ordered[:page_size]
    has_more = len(ordered) > page_size
    next_cursor = (
        encode_cursor(scope, str(page[-1]["ts"]), str(page[-1]["item_id"]))
        if has_more and page
        else None
    )
    return {
        "items": page,
        "next_cursor": next_cursor,
        "has_more": bool(has_more),
        "returned": len(page),
        "scope": scope,
    }


# ---------------------------------------------------------------------------
# Public state / company disclosures
# ---------------------------------------------------------------------------


def _public_facts_safe(cutoff: datetime) -> list[dict[str, Any]]:
    try:
        from ifrontier.services.world_facts_views import list_visible_facts

        return list(list_visible_facts(audience="public", as_of=cutoff))
    except Exception:
        return []


def _fact_reports_safe(fact_key: str, cutoff: datetime) -> list[dict[str, Any]]:
    try:
        from ifrontier.services.world_facts_views import list_public_reports

        return list(list_public_reports(fact_key, as_of=cutoff))
    except Exception:
        return []


def build_current_state(
    *,
    now: datetime | str | None = None,
    symbols: Iterable[str] | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    """One group of still-valid *public* state, with observation time.

    Only currently active public facts (not retracted, not ended by a public
    successor) and the latest public company disclosure are included.  An
    undisclosed fact or an internal company state can never appear here; if
    nothing is known the summary says so instead of inferring "recovered".
    """
    now_dt = _now(now)
    wanted = {str(s).upper() for s in (symbols or []) if str(s or "").strip()}
    items: list[dict[str, Any]] = []
    try:
        classified = lifecycle.classify_public_facts(now=now_dt)
    except Exception:
        classified = []
    for fact in classified:
        if str(fact.get("state")) != "active":
            continue
        fsymbols = set(fact.get("symbols") or [])
        if wanted and not (fsymbols & wanted):
            continue
        disclosed = _dt(fact.get("disclosed_at"))
        occurred = _dt(fact.get("occurred_at"))
        summary = str(fact.get("summary") or fact.get("fact_key") or "")
        items.append(
            {
                "state_key": f"fact:{fact['fact_key']}",
                "kind": "world_fact",
                "fact_key": fact["fact_key"],
                "state": "active",
                "state_label": "仍有效",
                "text": f"{summary}（{StateLabel['active']}；公开于 {_iso(disclosed)}）",
                "since": _iso(occurred) or _iso(disclosed),
                "observed_at": _iso(now_dt),
                "disclosed_at": _iso(disclosed),
                "symbols": sorted(fsymbols),
                "source": {"type": "public_fact", "id": fact["fact_key"]},
                "visibility": "PUBLIC",
            }
        )
    # Latest approved public company disclosure per symbol (public projection).
    try:
        disclosures = hist_db.company_disclosure_rows(
            sorted(wanted) if wanted else None, as_of=_iso(now_dt), limit=400
        )
    except Exception:
        disclosures = []
    latest_by_symbol: dict[str, dict[str, Any]] = {}
    for row in disclosures:
        symbol = str(row.get("symbol") or "").upper()
        if not symbol:
            continue
        prior = latest_by_symbol.get(symbol)
        if prior is None or str(row.get("disclosed_at") or "") > str(prior.get("disclosed_at") or ""):
            latest_by_symbol[symbol] = row
    for symbol, row in sorted(latest_by_symbol.items()):
        disclosed = _dt(row.get("disclosed_at"))
        items.append(
            {
                "state_key": f"company:{symbol}",
                "kind": "company_state",
                "symbol": symbol,
                "state": str(row.get("state") or ""),
                "state_label": "最近公开披露",
                "text": (
                    f"{symbol} 最近公开披露：{row.get('state')}"
                    f"（{row.get('reason') or '无原因说明'}；披露于 {_iso(disclosed)}）"
                ),
                "since": _iso(disclosed),
                "observed_at": _iso(now_dt),
                "disclosed_at": _iso(disclosed),
                "symbols": [symbol],
                "source": {"type": "company_disclosure", "id": str(row.get("disclosure_id") or "")},
                "visibility": "PUBLIC",
            }
        )
    items = items[: max(1, int(limit))]
    text = (
        "；".join(str(it["text"]) for it in items)
        if items
        else f"截至 {_iso(now_dt)}，没有已知的公开有效状态（近况不明）"
    )
    return {
        "as_of": _iso(now_dt),
        "observed_at": _iso(now_dt),
        "symbols": sorted(wanted),
        "items": items,
        "text": text,
        "visibility": "PUBLIC",
    }


# ---------------------------------------------------------------------------
# Item builders (news known by observer, public facts, company disclosures)
# ---------------------------------------------------------------------------


def _news_items_at(
    observer: str, cutoff: datetime, *, limit: int = 120
) -> list[dict[str, Any]]:
    """News versions this observer could know at ``cutoff`` (bounded).

    Ancestry (parent/root variant ids, original material date) is exposed only
    for ancestors the observer actually knew at ``cutoff``: the batch below
    resolves observer knowledge for all candidate versions and their ancestors
    with one bounded delivery/receipt lookup plus one broadcast lookup, so a
    10k-history page never launches per-item event scans.  Versions whose root
    was not received keep ``root_variant_id=None`` and their own publication
    date as ``raw_date``; a root delivered after the cutoff never back-fills an
    earlier replay snapshot.
    """
    cutoff_iso = _iso(cutoff) or ""
    receipts = hist_db.observer_receipt_rows(observer, end=cutoff_iso, limit=limit)
    deliveries = hist_db.observer_delivery_rows(observer, end=cutoff_iso, limit=limit)
    broadcasts = hist_db.public_broadcast_events(
        end=cutoff_iso, limit=limit, ascending=False
    )
    info: dict[str, dict[str, Any]] = {}

    def _entry(vid: str) -> dict[str, Any]:
        return info.setdefault(
            vid,
            {
                "known_at": None,
                "public_at": None,
                "received": False,
                "via": None,
                "delivery_reason": "",
            },
        )

    def _touch(vid: str, ts: datetime | None, via: str, **extra: Any) -> None:
        if not vid or ts is None or ts > cutoff:
            return
        entry = _entry(vid)
        if entry["known_at"] is None or ts < entry["known_at"]:
            entry["known_at"] = ts
            entry["via"] = via
        for key, value in extra.items():
            if key == "from_actor" and value:
                entry.setdefault("from_actors", set()).add(str(value))
            elif value and not entry.get(key):
                entry[key] = value

    for row in receipts:
        _touch(
            str(row.get("variant_id") or ""),
            _dt(row.get("delivered_at")),
            "receipt",
            received=True,
            delivery_reason=str(row.get("delivery_reason") or ""),
        )
    for row in deliveries:
        _touch(
            str(row.get("variant_id") or ""),
            _dt(row.get("delivered_at")),
            "delivery",
            received=True,
            delivery_reason=str(row.get("delivery_reason") or ""),
            from_actor=str(row.get("from_actor_id") or ""),
        )
    for row in broadcasts:
        _touch(
            str(row.get("variant_id") or ""),
            _dt(row.get("occurred_at")),
            "broadcast",
            public_at=_dt(row.get("occurred_at")),
        )

    cfg = lifecycle.load_lifecycle_config()
    items: list[dict[str, Any]] = []
    variant_ids = list(info)
    if not variant_ids:
        return []
    safe_map = {row["variant_id"]: row for row in hist_db.safe_variant_rows(variant_ids)}
    # Batch helpers: one broadcast lookup + one own-delivery/receipt lookup for
    # the candidate versions and every ancestor they reference.
    broadcast_map = hist_db.broadcast_times_by_variant(variant_ids, end=cutoff_iso)
    lin_map: dict[str, dict[str, Any] | None] = {
        vid: lifecycle.lineage(vid, resolve_public=False) for vid in variant_ids
    }
    ancestor_ids: list[str] = []
    for lin in lin_map.values():
        if lin:
            for ancestor in lin["chain"][1:]:
                aid = str(ancestor.get("variant_id") or "")
                if aid and aid not in ancestor_ids:
                    ancestor_ids.append(aid)
    ancestor_safe = (
        {row["variant_id"]: row for row in hist_db.safe_variant_rows(ancestor_ids)}
        if ancestor_ids
        else {}
    )
    ancestor_public = (
        hist_db.broadcast_times_by_variant(ancestor_ids, end=cutoff_iso)
        if ancestor_ids
        else {}
    )
    ancestor_meta = hist_db.observer_material_meta(observer, ancestor_ids) if ancestor_ids else {}

    def _ancestor_known(ancestor: Mapping[str, Any]) -> bool:
        aid = str(ancestor.get("variant_id") or "")
        meta = ancestor_meta.get(aid) or {}
        times = [
            d
            for d in (
                _dt(meta.get("receipt_delivered_at")),
                _dt(meta.get("delivery_row_delivered_at")),
                _dt(ancestor_public.get(aid)),
            )
            if d is not None and d <= cutoff
        ]
        if times:
            return True
        # Author (and publisher, from the safe row) knows the version from its
        # publication; owner lookup is intentionally omitted in this batch path.
        if str(ancestor.get("author_id") or "") == str(observer):
            pub = _dt(ancestor.get("published_at")) or _dt(ancestor.get("created_at"))
            if pub is None or pub <= cutoff:
                return True
        safe_anc = ancestor_safe.get(aid) or {}
        if str(safe_anc.get("publisher_id") or "") == str(observer):
            pub = _dt(safe_anc.get("published_at")) or _dt(safe_anc.get("created_at"))
            if pub is None or pub <= cutoff:
                return True
        return False

    for vid in variant_ids:
        entry = info[vid]
        safe = safe_map.get(vid)
        known = entry["known_at"]
        if safe is None or known is None or known > cutoff:
            continue
        lin = lin_map.get(vid)
        public_dt = _dt(broadcast_map.get(vid)) or entry.get("public_at")
        if public_dt is not None and public_dt > cutoff:
            public_dt = None
        # Visible ancestry at this cutoff (contiguous from the version upward).
        visible_chain: list[str] = []
        if lin and lin.get("chain") and len(lin["chain"]) > 1:
            for ancestor in lin["chain"][1:]:
                if not _ancestor_known(ancestor):
                    break
                visible_chain.append(str(ancestor.get("variant_id") or ""))
        root_id = str(lin.get("root_variant_id") or "") if lin else ""
        if lin and len(lin.get("chain") or []) <= 1:
            visible_parent: str | None = None
            visible_root: str | None = root_id or None
            is_derived = False
        else:
            visible_parent = visible_chain[0] if visible_chain else None
            reached_root = bool(root_id and visible_chain and visible_chain[-1] == root_id)
            visible_root = root_id if reached_root else None
            is_derived = bool(visible_parent)
        root_visible = bool(visible_root)
        raw_visible = (
            _dt(lin.get("raw_date")) if (lin and root_visible) else _dt(safe.get("published_at"))
        )
        natural_end = cfg.natural_end(raw_visible) if raw_visible is not None else None
        items.append(
            {
                "item_id": f"news:{vid}",
                "kind": "news",
                "ts": _iso(known),
                "known_at": _iso(known),
                "first_received_at": _iso(known) if entry.get("received") else None,
                "delivered_at": _iso(known),
                "published_at": safe.get("published_at") or None,
                "version_published_at": (
                    _iso(lin.get("version_published_at")) if lin else None
                ),
                "raw_date": _iso(raw_visible),
                "public_at": _iso(public_dt),
                "visibility": "PUBLIC" if public_dt is not None else "PRIVATE",
                "received_via": entry.get("via"),
                "received": bool(entry.get("received")),
                "delivery_reason": entry.get("delivery_reason") or "",
                "variant_id": vid,
                "card_id": safe["card_id"],
                "source_group": safe["card_id"],
                "root_variant_id": visible_root,
                "visible_root_variant_id": visible_root,
                "parent_variant_id": visible_parent,
                "visible_ancestors": visible_chain,
                "author_id": safe.get("author_id") or "",
                "publisher_id": safe.get("publisher_id"),
                "symbols": list(safe.get("symbols") or []),
                "title": _short(safe.get("text"), 72),
                "text": safe.get("text") or "",
                "is_correction": is_derived,
                "old_news": bool(natural_end is not None and known >= natural_end),
                "source": {"type": "news", "id": vid},
                "extra": {
                    "mutation_depth": int(safe.get("mutation_depth") or 0),
                    "parent_variant_id": visible_parent,
                    "visible_root_variant_id": visible_root,
                    "from_actor_ids": sorted(entry.get("from_actors") or []),
                },
            }
        )
    return _sort_items(items)


def _fact_publication_items(
    *,
    cutoff: datetime,
    fact_keys: Iterable[str] | None = None,
    symbols: Iterable[str] | None = None,
    limit: int = 300,
) -> list[dict[str, Any]]:
    """Public fact reports/corrections/retractions disclosed by ``cutoff``."""
    wanted = {str(s).upper() for s in (symbols or []) if str(s or "").strip()}
    keys = [str(k) for k in (fact_keys or [])]
    if not keys:
        keys = [str(f.get("fact_key") or "") for f in _public_facts_safe(cutoff)]
    keys = [k for k in dict.fromkeys(keys) if k]
    states: dict[str, dict[str, Any]] = {}
    try:
        states = {
            str(e["fact_key"]): e for e in lifecycle.classify_public_facts(now=cutoff)
        }
    except Exception:
        states = {}
    items: list[dict[str, Any]] = []
    for key in keys[:200]:
        reports = _fact_reports_safe(key, cutoff)
        symbols_here = set((states.get(key) or {}).get("symbols") or [])
        for pub in reports:
            disclosed = _dt(pub.get("disclosed_at"))
            if disclosed is None or disclosed > cutoff:
                continue
            relation = str(pub.get("relation") or pub.get("publication_status") or "REPORTS").upper()
            if relation not in _REPORT_RELATIONS:
                continue
            psymbols = _symbols_from_scope(pub.get("scope"), pub.get("subject"))
            event_symbols = sorted(set(psymbols) | symbols_here)
            if wanted and not (set(event_symbols) & wanted):
                continue
            version = pub.get("version")
            is_retract = relation == "RETRACTS"
            is_correct = relation == "CORRECTS"
            kind = "fact_retraction" if is_retract else ("fact_correction" if is_correct else "fact_report")
            label = {
                "REPORTS": "公开报道",
                "CORRECTS": "更正",
                "RETRACTS": "撤回/误报",
                "CONTRADICTS": "相反报道",
            }.get(relation, relation)
            state = states.get(key) or {}
            summary = str(pub.get("summary") or state.get("summary") or key)
            occurred = _dt(pub.get("occurred_at"))
            items.append(
                {
                    "item_id": f"factpub:{key}:{version}:{relation}",
                    "kind": kind,
                    "ts": _iso(disclosed),
                    "known_at": _iso(disclosed),
                    "public_at": _iso(disclosed),
                    "disclosed_at": _iso(disclosed),
                    "occurred_at": _iso(occurred),
                    "visibility": "PUBLIC",
                    "fact_key": key,
                    "relation": relation,
                    "version": version,
                    "symbols": event_symbols,
                    "title": f"公开{label}：{_short(summary, 64)}",
                    "text": f"{label}：{summary}（发生于 {_iso(occurred)}，公开于 {_iso(disclosed)}）",
                    "fact_state_at_cutoff": state.get("state"),
                    "ended_by": state.get("ended_by"),
                    "retracted_at": state.get("retracted_at"),
                    "news_card_id": pub.get("news_card_id"),
                    "news_variant_id": pub.get("news_variant_id"),
                    "source": {"type": "world_fact", "id": key},
                    "extra": {"subject": pub.get("subject"), "scope": pub.get("scope")},
                }
            )
    items.sort(key=lambda it: (str(it["ts"]), str(it["item_id"])), reverse=True)
    return items[: max(1, int(limit))]


def _company_items(
    *,
    cutoff: datetime,
    symbols: Iterable[str] | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    rows = hist_db.company_disclosure_rows(
        [str(s).upper() for s in symbols] if symbols else None,
        as_of=_iso(cutoff),
        limit=limit,
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        disclosed = _dt(row.get("disclosed_at"))
        if disclosed is None or disclosed > cutoff:
            continue
        symbol = str(row.get("symbol") or "").upper()
        state = str(row.get("state") or "")
        reason = str(row.get("reason") or "")
        items.append(
            {
                "item_id": f"company:{row.get('disclosure_id')}",
                "kind": "company_disclosure",
                "ts": _iso(disclosed),
                "known_at": _iso(disclosed),
                "public_at": _iso(disclosed),
                "disclosed_at": _iso(disclosed),
                "occurred_at": _iso(row.get("occurred_at")),
                "visibility": "PUBLIC",
                "symbols": [symbol] if symbol else [],
                "title": f"{symbol} 公开披露：{state}",
                "text": f"{symbol} 公开披露状态 {state}（{reason or '无原因说明'}），披露于 {_iso(disclosed)}",
                "state": state,
                "reason": reason,
                "source": {"type": "company_disclosure", "id": str(row.get("disclosure_id") or "")},
            }
        )
    return _sort_items(items)



__all__ = [
    "HistoryError",
    "HistoryValidationError",
    "HistoryNotFoundError",
    "MAX_PAGE",
    "DEFAULT_PAGE",
    "encode_cursor",
    "decode_cursor",
    "build_current_state",
    "get_current_view",
    "get_changes",
    "list_history",
    "get_known_at",
    "build_public_chronicle",
    "build_personal_review",
    "build_offline_summary",
]

_VIEW_EXPORTS = {"get_current_view", "get_changes", "list_history", "get_known_at"}
_CHRONICLE_EXPORTS = {"build_public_chronicle", "build_personal_review", "build_offline_summary"}


def __getattr__(name: str):
    # Lazy re-exports keep the import graph acyclic: views/chronicle import
    # this core module, callers keep importing only ``news_history``.
    if name in _VIEW_EXPORTS:
        from ifrontier.services import news_history_views as views

        return getattr(views, name)
    if name in _CHRONICLE_EXPORTS:
        from ifrontier.services import news_history_chronicle as chronicle

        return getattr(chronicle, name)
    raise AttributeError(name)
