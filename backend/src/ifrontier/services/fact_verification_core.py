"""Shared read-only helpers for fact verification (split from fact_verification).

Design 18 E01/E02.  Low-level, side-effect-free building blocks shared by the
per-domain verification modules:

* status aliases, target schema and ledger notes;
* period/as-of normalization and result-shaping helpers;
* contract context/settlement evidence readers used by contract execution,
  account payment and investigation;
* bounded ledger move resolution with logical-time attribution.

Nothing here writes SQLite rows, appends events, advances a clock, calls a
model or performs an HTTP request.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Mapping, Sequence

from ifrontier.services import evidence_sources as ev
from ifrontier.services.evidence_sources import (
    Period,
    SourceUnavailable,
    build_result,
    denied_result,
    make_coverage,
)

_CS = ev.STATUS_CONFIRMED
_CNO = ev.STATUS_CONFIRMED_NOT_OCCURRED
_CNV = ev.STATUS_CONFIRMED_NOT_VALID
_CNF = ev.STATUS_CHECKED_NOT_FOUND
_INSUF = ev.STATUS_INSUFFICIENT
_UNAVAIL = ev.STATUS_RECORD_UNAVAILABLE
_NYD = ev.STATUS_NOT_YET_DUE
_UNSUP = ev.STATUS_UNSUPPORTED

_LEDGER_NOTE = (
    "room ledger covers recorded system CASH/EQUITY movements; opening balances, "
    "initial positions and direct market-maker regeneration are not ledger entries; "
    "no external chain is modelled"
)
_TARGET_KEYS = {
    ev.FACT_ASSET_TRANSFER: {"asset_type", "symbol", "from_account", "to_account", "via_contract_id"},
    ev.FACT_ACCOUNT_PAYMENT: {"account_id", "to_account", "contract_id"},
    ev.FACT_CONTRACT_EXECUTION: {"contract_id", "claim", "via_contract_id"},
    ev.FACT_RIGHT_VALIDITY: {"credential_id", "claim", "via_contract_id"},
    ev.FACT_RIGHT_USAGE: {"credential_id", "via_contract_id"},
    ev.FACT_STATEMENT_ISSUED: {"principal", "claim_id", "statement_id", "case_id", "via_contract_id"},
    ev.FACT_NEWS_PUBLICATION: {"variant_id", "card_id"},
    ev.FACT_COMPANY_REGISTRATION: {"symbol", "claim", "basis"},
    ev.FACT_WORLD_EVENT: {"fact_key", "claim"},
}


def _time_args(period: Mapping[str, Any] | None, as_of: Any) -> tuple[datetime, Period]:
    as_of_dt = ev.resolve_as_of(as_of)
    return as_of_dt, ev.normalize_period(period, as_of_dt)


def _clean(value: Any) -> Any:
    if isinstance(value, datetime):
        return ev.iso(value)
    if isinstance(value, float):
        return round(float(value), 9)
    if isinstance(value, Mapping):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


def _missing_source(
    *, fact_type: str, observer: object, target: Mapping[str, Any], period: Period,
    as_of: datetime, exc: Exception, scope: str, reason: str = "source_unavailable",
) -> dict[str, Any]:
    return build_result(
        fact_type=fact_type, observer=observer, target=target, period=period, as_of=as_of,
        status=_UNAVAIL, reason_code=reason, detail={"source_unavailable": True},
        provenance=[],
        coverage=make_coverage(scope=scope, complete=False, period=period, gaps=[reason]),
        unknowns=["required evidence source is not available in this room"],
        summary="The required evidence source is unavailable; no fact is asserted.",
    )


def _empty_denied(fact_type: str, observer: object, target: Mapping[str, Any], as_of: datetime) -> dict[str, Any]:
    period = ev.normalize_period(None, as_of)
    return denied_result(fact_type=fact_type, observer=observer, target=target, period=period, as_of=as_of)


def _identity_in(value: object, candidates: Sequence[object]) -> bool:
    return any(ev.identities_match(value, c) for c in candidates if c)


# ---------------------------------------------------------------------------
# Contract context and settlement evidence
# ---------------------------------------------------------------------------


def _contract_context(contract_id: str) -> tuple[Any, list[dict[str, Any]] | None, bool, str | None]:
    row = ev.fetch_contract(contract_id)
    try:
        events, truncated = ev.contract_events(contract_id)
        return row, events, truncated, None
    except SourceUnavailable as exc:
        return row, None, False, str(exc)


def _contract_terms(row: Any, events: Sequence[Mapping[str, Any]] | None) -> dict[str, Any]:
    if row is not None:
        try:
            terms = json.loads(row["terms_json"] or "{}")
        except (TypeError, ValueError):
            terms = {}
        if isinstance(terms, dict):
            return terms
    for event in events or []:
        if event.get("logical_type") == "contract.created":
            terms = event.get("payload", {}).get("terms")
            if isinstance(terms, dict):
                return terms
    return {}


def _terms_has_reference(terms: Mapping[str, Any], target_id: str, *, right: bool) -> bool:
    if right:
        strings: list[str] = []

        def walk(value: Any) -> None:
            if isinstance(value, str):
                strings.append(value)
            elif isinstance(value, Mapping):
                for item in value.values():
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)

        walk(terms)
        return target_id in strings
    text = ev.canonical_json(dict(terms))
    return (f"contract.status:{target_id}" in text) or (f"contract.runs:{target_id}" in text)


def _reference_authorized(
    observer: object, target_id: str, via_contract_id: str | None, *, right: bool = False
) -> bool:
    if not via_contract_id or via_contract_id == target_id:
        return False
    try:
        via_row, via_events, _trunc, _err = _contract_context(via_contract_id)
    except SourceUnavailable:
        return False
    direct = bool(
        via_row is not None and ev.contract_authorized(observer, via_contract_id, row=via_row)
    ) or bool(
        via_row is None and via_events and ev.contract_authorized(observer, via_contract_id, events=via_events)
    )
    if not direct:
        return False
    return _terms_has_reference(_contract_terms(via_row, via_events), target_id, right=right)


def _contract_state_at(
    row: Any, events: Sequence[Mapping[str, Any]], as_of: datetime
) -> tuple[str, dict[str, int], bool]:
    """Approximate status/runs at ``as_of`` from lifecycle events, never looking
    at post-``as_of`` status as if it were known earlier."""
    status = "DRAFT"
    runs: dict[str, int] = {}
    defaulted_sids: set[str] = set()
    events_after = False
    for event in events:
        t = ev.parse_iso(event.get("occurred_at"))
        if t is None:
            continue
        if t > as_of:
            events_after = True
            continue
        lt = event.get("logical_type")
        p = event.get("payload", {})
        if lt == "contract.created":
            status = "DRAFT"
        elif lt == "contract.signed":
            status = "SIGNED"
        elif lt == "contract.activated":
            status = "ACTIVE"
        elif lt == "contract.suspended":
            status = "SUSPENDED"
        elif lt == "contract.terminated":
            status = "TERMINATED"
        elif lt == "contract.rule_executed":
            if p.get("executed") is True:
                rid = str(p.get("rule_id") or "")
                runs[rid] = runs.get(rid, 0) + 1
                if p.get("completes_contract") is True:
                    status = "SETTLED"
        elif lt == "contract.defaulted":
            defaulted_sids.add(str(p.get("settlement_event_id") or ""))
            status = "DEFAULTED"
        elif lt == "contract.settled":
            if str(p.get("settlement_event_id") or "") not in defaulted_sids:
                status = "SETTLED"
    if row is not None and not events_after:
        status = str(row["status"] or status)
        try:
            rule_state = json.loads(row["rule_state_json"] or "{}")
        except (TypeError, ValueError):
            rule_state = {}
        if isinstance(rule_state, dict):
            runs = {
                str(k): int((v or {}).get("runs") or 0)
                for k, v in rule_state.items()
                if isinstance(v, dict)
            }
    return status, runs, events_after


def _collect_settlements(events: Sequence[Mapping[str, Any]], as_of: datetime) -> dict[str, dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for event in events:
        t = ev.parse_iso(event.get("occurred_at"))
        if t is None or t > as_of:
            continue
        lt = event.get("logical_type")
        if lt not in {"contract.rule_executed", "contract.settled", "contract.defaulted"}:
            continue
        p = event.get("payload", {})
        sid = p.get("settlement_event_id")
        if not sid:
            continue
        sid = str(sid)
        g = groups.setdefault(sid, {
            "settlement_event_id": sid, "occurred_at": t, "kinds": [], "rule_ids": [],
            "executed": None, "manual_recorded": False, "fill_ratio": None,
            "declared_scaled_legs": None, "declared_evidence": False,
        })
        if t < g["occurred_at"]:
            g["occurred_at"] = t
        if lt not in g["kinds"]:
            g["kinds"].append(lt)
        if lt == "contract.rule_executed":
            if p.get("executed") is True:
                g["executed"] = True
                rid = str(p.get("rule_id") or "")
                if rid and rid not in g["rule_ids"]:
                    g["rule_ids"].append(rid)
            elif p.get("executed") is False and g["executed"] is None:
                g["executed"] = False
        else:
            if lt == "contract.settled":
                g["manual_recorded"] = True
            if lt == "contract.defaulted" and p.get("fill_ratio") is not None:
                g["fill_ratio"] = p.get("fill_ratio")
        te = p.get("transfer_evidence")
        if isinstance(te, dict):
            g["declared_evidence"] = True
            if isinstance(te.get("scaled_legs"), list):
                g["declared_scaled_legs"] = list(te.get("scaled_legs") or [])
    return groups


def _settlement_consistency_gaps(
    settlements: Mapping[str, Mapping[str, Any]], status_at: str, runs_at: Mapping[str, int]
) -> list[str]:
    gaps: list[str] = []
    executed_events = [g for g in settlements.values() if g["executed"] is True]
    if status_at in {"SETTLED", "DEFAULTED"} and not settlements:
        gaps.append("terminal_status_without_settlement_event")
    if any(int(n or 0) > 0 for n in runs_at.values()) and not executed_events:
        gaps.append("runs_without_executed_rule_event")
    return gaps


def _visible_legs(legs: Sequence[Mapping[str, Any]], visible: set[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for leg in legs:
        item = dict(leg)
        if item.get("from") not in visible:
            item["from"] = None
            item["counterparty_withheld"] = True
        if item.get("to") not in visible:
            item["to"] = None
            item["counterparty_withheld"] = True
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# Ledger move attribution
# ---------------------------------------------------------------------------


def _ledger_moves(
    account_id: str, *, asset_type: str, symbol: str, direction: str,
    resolver: ev.LedgerTimeResolver, period: Period,
) -> dict[str, Any]:
    entries, truncated = ev.ledger_entries_for_account(account_id)
    moves: list[dict[str, Any]] = []
    unresolved = 0
    for entry in entries:
        if str(entry.get("asset_type") or "").upper() != asset_type:
            continue
        if str(entry.get("symbol") or "") != symbol:
            continue
        delta = float(entry.get("delta") or 0.0)
        if direction == "out" and delta >= -1e-12:
            continue
        if direction == "in" and delta <= 1e-12:
            continue
        event_id = str(entry.get("event_id") or "")
        occurred_at, kind, linked = resolver.resolve(event_id)
        if occurred_at is None:
            unresolved += 1
            continue
        if not period.includes(occurred_at):
            continue
        siblings = ev.ledger_entries_for_event(event_id)
        qty = abs(delta)
        own = str(entry.get("account_id") or "").lower()
        counterparts = sorted({
            str(s.get("account_id") or "").lower()
            for s in siblings
            if str(s.get("account_id") or "").lower() != own
            and str(s.get("asset_type") or "").upper() == asset_type
            and str(s.get("symbol") or "") == symbol
            and (
                (direction == "out" and float(s.get("delta") or 0.0) > 1e-12 and abs(float(s.get("delta") or 0.0) - qty) <= 1e-6)
                or (direction == "in" and float(s.get("delta") or 0.0) < -1e-12 and abs(float(s.get("delta") or 0.0) + qty) <= 1e-6)
            )
        })
        moves.append({
            "entry_id": str(entry.get("entry_id") or ""),
            "event_id": event_id,
            "account_id": own,
            "occurred_at": occurred_at,
            "quantity": qty,
            "counterparties": counterparts,
            "unpaired": not counterparts,
            "event_kind": kind,
            "event_type": (linked or {}).get("event_type"),
        })
    return {
        "moves": moves, "unresolved": unresolved, "truncated": truncated,
        "rows_examined": len(entries),
    }
