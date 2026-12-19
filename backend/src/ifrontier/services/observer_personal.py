"""Observer-scoped personal experiences, obligations and relevant old memory.

Split out of :mod:`observer_history` to keep each module below the 1000-line
review budget; the public functions are re-exported from ``observer_history``.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_history as hist_db
from ifrontier.infra.sqlite import news_mutation as mutation_db
from ifrontier.services import news_lifecycle as lifecycle
from ifrontier.services.game_time import parse_time_utc
from ifrontier.services.news_intelligence import NewsIntelligenceEngine, build_reader_view

DIRECTION_UP = "UP"
DIRECTION_DOWN = "DOWN"
DIRECTION_NEUTRAL = "NEUTRAL"
DIRECTION_UNKNOWN = "UNKNOWN"

_TERMINAL_CONTRACT_STATUSES = frozenset(
    {"SETTLED", "DEFAULTED", "TERMINATED", "FAILED", "CANCELLED", "COMPLETED", "COMPLETED_EARLY"}
)
_DEADLINE_KEYS = (
    "deadline_at",
    "due_at",
    "payment_deadline",
    "next_payment_at",
    "margin_call_at",
    "margin_deadline_at",
    "expires_at",
    "deadline",
)
_CONTRACT_EVENT_LABELS = {
    "contract.created": "创建",
    "contract.signed": "签署",
    "contract.activated": "生效",
    "contract.joined": "加入",
    "contract.invited": "受邀",
    "contract.settled": "结算",
    "contract.defaulted": "违约",
    "contract.terminated": "终止",
    "contract.suspended": "中止",
    "contract.amended": "修订",
    "contract.rule_executed": "规则执行",
    "contract.proposal_created": "提案",
    "contract.proposal_approved": "提案通过",
}

def _now(now: datetime | str | None = None) -> datetime:
    return lifecycle.resolve_now(now)


def _dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        return parse_time_utc(value, name="timestamp")
    except (TypeError, ValueError):
        return None


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


def _short(text: Any, limit: int = 80) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)] + "…"


def _claim_row(variant_id: str) -> dict[str, Any] | None:
    try:
        return mutation_db.get_claim(str(variant_id))
    except Exception:
        return None


def _direction_for(
    variant_id: str, safe: Mapping[str, Any], *, now: datetime
) -> dict[str, Any]:
    """Reader-visible polarity for one version (never hidden truth)."""
    claim_row = _claim_row(variant_id) or {}
    claim = claim_row.get("claim") if isinstance(claim_row.get("claim"), dict) else None
    ctx = {
        "variant_id": str(variant_id),
        "card_id": safe.get("card_id"),
        "source_id": safe.get("card_id"),
        "text": safe.get("text") or "",
        "author_id": safe.get("author_id") or "",
        "mutation_depth": int(safe.get("mutation_depth") or 0),
        "symbols": list(safe.get("symbols") or []),
        "kind": safe.get("kind") or "UNKNOWN",
        "parent_variant_id": safe.get("parent_variant_id"),
        "published_at": safe.get("published_at") or "",
        "visible_claim": claim,
        "claim_text": claim_row.get("claim_text") or "",
    }
    view = build_reader_view(variant_id=str(variant_id), ctx=ctx)
    signal = NewsIntelligenceEngine().build_reader_signal(view, now=now)
    values = [float(v) for v in (signal.direction_map or {}).values()]
    polarity = round(sum(values) / len(values), 6) if values else 0.0
    if not values:
        direction = DIRECTION_UNKNOWN
    elif polarity > 0.15:
        direction = DIRECTION_UP
    elif polarity < -0.15:
        direction = DIRECTION_DOWN
    else:
        direction = DIRECTION_NEUTRAL
    return {
        "direction": direction,
        "direction_map": {str(k): float(v) for k, v in (signal.direction_map or {}).items()},
        "polarity": polarity,
        "visible_claim": claim,
        "claim": claim,
        "claim_text": str(claim_row.get("claim_text") or ""),
        "claim_panel": str(signal.visible_claim_panel or ""),
        "claim_text_conflict": bool(signal.claim_text_conflict),
        "source_group": str(view.source_group or safe.get("card_id") or ""),
    }


def _opposes(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    da, db = str(a.get("direction") or ""), str(b.get("direction") or "")
    return (da == DIRECTION_UP and db == DIRECTION_DOWN) or (
        da == DIRECTION_DOWN and db == DIRECTION_UP
    )


def _contract_deadlines(contract: Mapping[str, Any]) -> list[dict[str, Any]]:
    terms = contract.get("terms") or {}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    if not isinstance(terms, Mapping):
        return out
    for key in _DEADLINE_KEYS:
        ts = _dt(terms.get(key))
        if ts is not None and _iso(ts) not in seen:
            seen.add(_iso(ts) or "")
            out.append({"label": key, "deadline": ts})
    margin = terms.get("margin_call") or terms.get("margin") or terms.get("追保")
    if isinstance(margin, Mapping):
        ts = _dt(margin.get("due_at") or margin.get("deadline_at"))
        if ts is not None and _iso(ts) not in seen:
            seen.add(_iso(ts) or "")
            out.append({"label": "margin_call", "deadline": ts})
    obligations = terms.get("obligations")
    if isinstance(obligations, list):
        for item in obligations:
            if isinstance(item, Mapping):
                ts = _dt(item.get("due_at") or item.get("deadline_at"))
                if ts is not None and _iso(ts) not in seen:
                    seen.add(_iso(ts) or "")
                    out.append({"label": str(item.get("label") or "obligation"), "deadline": ts})
    out.sort(key=lambda entry: entry["deadline"])
    return out


def _contract_is_margin_call(contract: Mapping[str, Any]) -> bool:
    terms = contract.get("terms") or {}
    return isinstance(terms, Mapping) and any(
        key in terms for key in ("margin_call", "margin", "追保")
    )


def _contract_status_label(status: str) -> str:
    return {
        "DRAFT": "待签署",
        "SIGNED": "待生效",
        "ACTIVE": "生效中",
        "SUSPENDED": "中止",
        "PENDING": "待处理",
        "COUNTERED": "待确认",
    }.get(str(status or "").upper(), str(status or ""))


def list_obligations(
    observer: str, *, now: datetime | str | None = None, limit: int = 20
) -> list[dict[str, Any]]:
    """Personal obligations (contracts / margin-call deadlines), most urgent first.

    The project has no dedicated margin-call subsystem; a 追保 is represented by
    a real contract whose ``terms`` carry a deadline (``margin_call.due_at`` /
    ``deadline_at`` / ``due_at`` ...).  This is a documented projection, never
    inferred from hidden truth or from how many war articles were published.
    Large news storms cannot crowd these out: they are read from own contracts,
    not from the news feed, and returned in their own list.
    """
    now_dt = _now(now)
    rows: list[dict[str, Any]] = []
    contracts = hist_db.observer_contracts(observer, limit=max(20, int(limit) * 4))
    for contract in contracts:
        status = str(contract.get("status") or "").upper()
        if status in _TERMINAL_CONTRACT_STATUSES:
            continue
        deadlines = _contract_deadlines(contract)
        margin = _contract_is_margin_call(contract)
        if not deadlines:
            rows.append(
                {
                    "obligation_id": f"contract:{contract['contract_id']}",
                    "kind": "obligation",
                    "subtype": "margin_call_open" if margin else "contract_open",
                    "contract_id": contract["contract_id"],
                    "title": contract.get("title") or contract["contract_id"],
                    "contract_status": status,
                    "status_label": _contract_status_label(status),
                    "deadline": None,
                    "deadline_label": None,
                    "overdue": False,
                    "due_soon": False,
                    "ts": str(contract.get("updated_at") or contract.get("created_at") or ""),
                    "text": (
                        f"合约《{contract.get('title') or contract['contract_id']}》"
                        f"{_contract_status_label(status)}，未记录明确截止"
                    ),
                    "source": {"type": "contract", "id": contract["contract_id"]},
                }
            )
            continue
        for entry in deadlines:
            due = entry["deadline"]
            overdue = now_dt > due
            due_soon = not overdue and (due - now_dt) <= timedelta(seconds=300)
            label = "追保截止" if margin else (
                "保证金截止" if "margin" in entry["label"] else "截止"
            )
            rows.append(
                {
                    "obligation_id": f"contract:{contract['contract_id']}:{entry['label']}",
                    "kind": "obligation",
                    "subtype": "margin_call" if margin else "contract_due",
                    "contract_id": contract["contract_id"],
                    "title": contract.get("title") or contract["contract_id"],
                    "contract_status": status,
                    "status_label": _contract_status_label(status),
                    "deadline": _iso(due),
                    "deadline_label": entry["label"],
                    "overdue": bool(overdue),
                    "due_soon": bool(due_soon),
                    "ts": _iso(due),
                    "text": (
                        f"合约《{contract.get('title') or contract['contract_id']}》"
                        f"{_contract_status_label(status)}，{label} { _iso(due) }"
                        + ("（已过截止）" if overdue else "")
                    ),
                    "source": {"type": "contract", "id": contract["contract_id"]},
                }
            )
    def _sort_key(item: Mapping[str, Any]) -> tuple[int, str, str]:
        deadline = item.get("deadline")
        if deadline:
            return (0 if item.get("overdue") else 1, str(deadline), str(item["obligation_id"]))
        return (2, "9999", str(item["obligation_id"]))

    rows.sort(key=_sort_key)
    return rows[: max(1, int(limit))]


def list_personal_experiences(
    observer: str,
    *,
    now: datetime | str | None = None,
    symbols: Iterable[str] | None = None,
    since: datetime | str | None = None,
    limit: int = 40,
) -> list[dict[str, Any]]:
    """Own trades and contract events (bounded, observer-only)."""
    now_dt = _now(now)
    since_dt = _dt(since)
    wanted = {str(s).upper() for s in (symbols or []) if str(s or "").strip()}
    limit = max(1, int(limit))
    items: list[dict[str, Any]] = []

    # --- trades from own ledger entries (joined to trade event / print) ------
    # Ledger rows are selected by own account only; their ``created_at`` may be
    # wall-clock for trade entries while the event ``occurred_at`` carries the
    # room clock, so the time window filter is applied in Python below using the
    # event time (never the SQL wall-clock column).
    ledger_rows = hist_db.observer_ledger_rows(
        observer, limit=min(600, max(80, limit * 6))
    )
    by_event: dict[str, list[dict[str, Any]]] = {}
    for row in ledger_rows:
        etype = str(row.get("event_type") or "")
        if "trade" not in etype.lower():
            continue
        by_event.setdefault(str(row.get("event_id") or ""), []).append(row)
    for event_id, entries in by_event.items():
        ts_dt = _dt(entries[0].get("occurred_at")) or _dt(entries[0].get("created_at"))
        if ts_dt is None or ts_dt > now_dt:
            continue
        if since_dt is not None and ts_dt < since_dt:
            continue
        payload = entries[0].get("event_payload") or {}
        symbol = str(payload.get("symbol") or entries[0].get("symbol") or "").upper()
        if symbol == "CASH":
            symbol = ""
        if wanted and symbol not in wanted:
            continue
        price = entries[0].get("trade_price")
        qty = entries[0].get("trade_quantity")
        side = ""
        if str(payload.get("buy_account_id") or "").lower() == str(observer).lower():
            side = "买入"
        elif str(payload.get("sell_account_id") or "").lower() == str(observer).lower():
            side = "卖出"
        if not side:
            equity = next((e for e in entries if str(e.get("asset_type") or "").upper() == "EQUITY"), None)
            if equity is not None:
                side = "买入" if float(equity.get("delta") or 0) > 0 else "卖出"
                qty = qty if qty is not None else abs(float(equity.get("delta") or 0))
                symbol = symbol or str(equity.get("symbol") or "").upper()
        try:
            price_text = f"@ {float(price):.4g}" if price is not None else ""
            qty_text = f"{float(qty):.4g} 股" if qty is not None else ""
        except (TypeError, ValueError):
            price_text, qty_text = "", ""
        text = f"你在 {_iso(ts_dt)} {side} {symbol} {qty_text} {price_text}".strip()
        items.append(
            {
                "item_id": f"trade:{event_id}",
                "kind": "trade",
                "ts": _iso(ts_dt),
                "occurred_at": _iso(ts_dt),
                "title": f"{side} {symbol}".strip(),
                "text": text,
                "symbols": [symbol] if symbol else [],
                "side": side,
                "symbol": symbol,
                "price": float(price) if price is not None else None,
                "quantity": float(qty) if qty is not None else None,
                "source": {"type": "trade", "id": event_id},
            }
        )

    # --- contract events for own contracts ------------------------------------
    contracts = hist_db.observer_contracts(observer, limit=80)
    titles = {str(c["contract_id"]): str(c.get("title") or c["contract_id"]) for c in contracts}
    events = hist_db.contract_events(titles.keys(), limit=min(300, max(60, limit * 4)))
    for event in events:
        ts_dt = _dt(event.get("occurred_at"))
        if ts_dt is None or ts_dt > now_dt:
            continue
        if since_dt is not None and ts_dt < since_dt:
            continue
        etype = str(event.get("event_type") or "")
        canonical = etype
        if canonical.startswith("EventType."):
            canonical = canonical[len("EventType.") :].lower().replace("_", ".")
        label = _CONTRACT_EVENT_LABELS.get(canonical, canonical)
        payload = event.get("payload") or {}
        note = payload.get("note") or payload.get("reason") or ""
        title = titles.get(str(event.get("contract_id")), str(event.get("contract_id")))
        text = f"合约《{title}》{label}（{_iso(ts_dt)}）"
        if isinstance(note, str) and note.strip() and canonical in {
            "contract.defaulted",
            "contract.settled",
            "contract.rule_executed",
            "contract.suspended",
        }:
            text += f"：{_short(note, 60)}"
        items.append(
            {
                "item_id": f"contract_event:{event['event_id']}",
                "kind": "contract_event",
                "ts": _iso(ts_dt),
                "occurred_at": _iso(ts_dt),
                "title": f"合约{label}",
                "text": text,
                "symbols": [],
                "contract_id": str(event.get("contract_id") or ""),
                "event_type": canonical,
                "source": {"type": "contract_event", "id": event["event_id"]},
            }
        )

    items.sort(key=lambda item: (str(item.get("ts") or ""), str(item.get("item_id") or "")), reverse=True)
    return items[:limit]


# ---------------------------------------------------------------------------
# Relevant old experience (at most a few candidates; caller keeps one)
# ---------------------------------------------------------------------------


def build_memory_candidates(
    observer: str,
    *,
    now: datetime | str | None = None,
    symbols: Iterable[str] | None = None,
    groups: Iterable[Mapping[str, Any]] | None = None,
    limit: int = 6,
) -> list[dict[str, Any]]:
    """Bounded, relevant past experiences for one observer.

    Sources: public facts about the same subjects (e.g. the earlier war / an
    earlier suspension), and the observer's own prior trades/contracts on the
    same symbols.  Only items that already existed before ``now`` are used;
    common memory may mention what the observer did, never a permanent ban.
    """
    now_dt = _now(now)
    wanted = {str(s).upper() for s in (symbols or []) if str(s or "").strip()}
    for group in groups or []:
        wanted.update(str(s).upper() for s in (group.get("symbols") or []))
    candidates: list[dict[str, Any]] = []

    # Past public facts on the same subject/symbols.
    try:
        classified = lifecycle.classify_public_facts(now=now_dt)
    except Exception:
        classified = []
    for fact in classified:
        fsymbols = set(fact.get("symbols") or [])
        subject = str(fact.get("subject") or "")
        subject_symbol = ""
        if subject.startswith("company:"):
            subject_symbol = subject[len("company:") :].upper()
        if wanted and not (
            fsymbols & wanted or (subject_symbol and subject_symbol in wanted)
        ):
            continue
        disclosed = _dt(fact.get("disclosed_at"))
        occurred = _dt(fact.get("occurred_at"))
        if disclosed is None or disclosed > now_dt:
            continue
        state = str(fact.get("state") or "")
        state_label = {
            "active": "仍有效",
            "ended": "后来结束",
            "retracted": "后来撤回/误报",
        }.get(state, state)
        text = (
            f"{_iso(disclosed)}（{state_label}）：{fact.get('summary') or fact.get('fact_key')}"
        )
        candidates.append(
            {
                "memory_id": f"fact:{fact['fact_key']}",
                "kind": "public_fact",
                "at": _iso(disclosed),
                "material_date": _iso(occurred) or _iso(disclosed),
                "text": text,
                "source": {"type": "public_fact", "id": fact["fact_key"]},
                "symbols": sorted(fsymbols),
                "relevance": 3 + (2 if fsymbols & wanted else 0) + (1 if state in {"ended", "retracted"} else 0),
            }
        )

    # Own past trades / contract events on the same symbols.
    own = list_personal_experiences(
        observer, now=now_dt, symbols=wanted or None, limit=12
    )
    for item in own:
        candidates.append(
            {
                "memory_id": str(item["item_id"]),
                "kind": "own_" + str(item["kind"]),
                "at": str(item.get("ts") or ""),
                "material_date": str(item.get("occurred_at") or item.get("ts") or ""),
                "text": str(item.get("text") or ""),
                "source": item.get("source") or {"type": "own", "id": item["item_id"]},
                "symbols": list(item.get("symbols") or []),
                "relevance": 2 + (2 if wanted and set(item.get("symbols") or []) & wanted else 0),
            }
        )

    # De-duplicate by memory id; keep the most relevant then most recent.
    unique: dict[str, dict[str, Any]] = {}
    for item in candidates:
        key = str(item["memory_id"])
        prior = unique.get(key)
        if prior is None or item.get("relevance", 0) > prior.get("relevance", 0):
            unique[key] = item
    ordered = sorted(
        unique.values(),
        key=lambda item: (int(item.get("relevance") or 0), str(item.get("at") or "")),
        reverse=True,
    )
    return ordered[: max(1, int(limit))]



__all__ = [
    "DIRECTION_UP",
    "DIRECTION_DOWN",
    "DIRECTION_NEUTRAL",
    "DIRECTION_UNKNOWN",
    "list_obligations",
    "list_personal_experiences",
    "build_memory_candidates",
]
