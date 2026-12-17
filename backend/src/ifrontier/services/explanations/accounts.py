from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.services.account_authority import account_readable_by
from ifrontier.services.game_time import economic_now
from .sources import (
    SCHEMA_VERSION,
    _EPS,
    _all_right_events,  # re-exported for the benchmark's internal baseline probes
    _denial,
    _finite,
    _fmt,
    _iso,
    _ledger_entries_for_account,
    _norm,
    _event_rows_by_event_ids,
    _event_rows_by_settlement_event_ids,
    _load_all_events,
    _parse_dt,
    _right_events_for_account,
    _right_status_after_event,
    _settlement_id_unindexable,
    _table_exists,
    _unit_for,
)
from .contracts import (
    explain_contract,
)


def _event_time_maps_from_events(
    events: Sequence[Dict[str, Any]],
) -> Tuple[Dict[str, Tuple[str, datetime]], Dict[str, Tuple[str, datetime]]]:
    """Build the legacy (by event_id, by settlement_event_id) time maps."""

    by_event: Dict[str, Tuple[str, datetime]] = {}
    by_settlement: Dict[str, Tuple[str, datetime]] = {}
    for event in events:
        dt = event.get("occurred_dt")
        if dt is None:
            continue
        occurred = event.get("occurred_at")
        by_event[event["event_id"]] = (occurred, dt)
        payload = event.get("payload") or {}
        sid = payload.get("settlement_event_id")
        if sid:
            previous = by_settlement.get(str(sid))
            if previous is None or dt < previous[1]:
                by_settlement[str(sid)] = (occurred, dt)
    return by_event, by_settlement


def _event_economic_time_maps() -> Tuple[Dict[str, Tuple[str, datetime]], Dict[str, Tuple[str, datetime]]]:
    """Full-table legacy time map (kept for benchmarks/back-compat)."""

    return _event_time_maps_from_events(_load_all_events())


def _event_economic_time_maps_for_event_ids(
    event_ids: Sequence[str],
) -> Tuple[Dict[str, Tuple[str, datetime]], Dict[str, Tuple[str, datetime]]]:
    """Time maps restricted to the ledger event ids an account actually needs.

    ``_entry_timing`` only ever looks up ``ledger_entries.event_id`` in the two
    maps.  Instead of loading every event row, fetch:

    * events whose own ``event_id`` is one of those ids (primary-key index);
    * events whose payload ``settlement_event_id`` is one of those ids (partial
      expression index, or a plain scan if the index is absent).

    Building the maps from only those rows is equivalent to building the full
    maps and performing the same lookups: map entries are keyed by event id /
    settlement id and are never consulted for ids outside this set.  Ties and
    malformed rows follow the original code exactly.  A SQL error (JSON1
    unavailable, or an old table shape) falls back to the full legacy map.
    """

    ids = [str(value) if value is not None else "" for value in event_ids]
    if not ids:
        return {}, {}
    try:
        by_event_rows = _event_rows_by_event_ids(ids)
        by_settlement_rows = _event_rows_by_settlement_event_ids(ids)
    except sqlite3.Error:
        return _event_economic_time_maps()
    by_event = _event_time_maps_from_events(by_event_rows)[0]
    by_settlement = _event_time_maps_from_events(by_settlement_rows)[1]
    if _unindexable_settlement_lookup(ids, by_event, by_settlement):
        # A legacy/corrupt payload could stringify a JSON object/array (Python
        # repr) or an extreme float into an id the expression index cannot
        # look up.  Only unresolved ids are inspected, so normal rooms never
        # take this full-map fallback.
        return _event_economic_time_maps()
    return by_event, by_settlement


def _unindexable_settlement_lookup(
    event_ids: Sequence[str],
    by_event: Dict[str, Tuple[str, datetime]],
    by_settlement: Dict[str, Tuple[str, datetime]],
) -> bool:
    """Whether an unresolved ledger event id could be a non-indexable link.

    ``str()`` of a JSON object/list settlement id is a Python container repr
    (``"{'a': 1}"`` / ``"[1, 2]"``), and extreme floats render in scientific
    notation that differs from SQLite's ``CAST(... AS TEXT)``.  If such an id
    is not resolved by the targeted maps, the legacy full map could still
    contain an entry for it, so the caller must fall back to the full map.
    Normal UUID/path/string ids, numeric ids and booleans are all resolved (or
    genuinely unlinked) by the targeted lookups and never trigger this.
    """

    for value in event_ids:
        key = str(value) if value is not None else ""
        if key in by_event or key in by_settlement:
            continue
        if _settlement_id_unindexable(key):
            return True
    return False


def _entry_timing(
    entry: Dict[str, Any],
    by_event: Dict[str, Tuple[str, datetime]],
    by_settlement: Dict[str, Tuple[str, datetime]],
) -> Dict[str, Any]:
    event_id = str(entry.get("event_id") or "")
    if event_id in by_event:
        occurred, dt = by_event[event_id]
        return {"economic_at": occurred, "economic_dt": dt, "time_basis": "event.occurred_at (event_id match)"}
    if event_id in by_settlement:
        occurred, dt = by_settlement[event_id]
        return {
            "economic_at": occurred,
            "economic_dt": dt,
            "time_basis": "event.occurred_at (settlement_event_id link)",
        }
    recorded = _parse_dt(entry.get("recorded_at"))
    return {
        "economic_at": entry.get("recorded_at"),
        "economic_dt": recorded,
        "time_basis": "wall_clock_fallback: ledger.created_at; economic time not linked to a stored event",
    }


_CONTRACT_INVOLVING_FIELDS = (
    "contract_id",
    "status",
    "title",
    "parties_json",
    "required_signers_json",
    "invited_parties_json",
    "signed_parties_json",
    "creator_id",
    "trigger_policy_json",
    "terms_json",
    "rule_state_json",
    "created_at",
    "activated_at",
    "updated_at",
    "kind",
    "has_rules",
)
_CONTRACTS_INVOLVING_SELECT = (
    "SELECT contract_id, status, title, parties_json, required_signers_json, "
    "invited_parties_json, signed_parties_json, creator_id, trigger_policy_json, "
    "terms_json, rule_state_json, created_at, activated_at, updated_at, kind, has_rules "
    "FROM contracts ORDER BY rowid ASC"
)


def _contract_row_view(row: Any) -> Dict[str, Any]:
    """Return exactly the legacy selected columns in their original order."""

    return {field: row[field] for field in _CONTRACT_INVOLVING_FIELDS}


def _contracts_involving_account(
    account_id: str, *, _candidates: Optional[Sequence[Any]] = None
) -> List[Dict[str, Any]]:
    """Contracts whose party/creator fields mention *account_id*.

    Uses a SQL raw-text candidate prefilter (see
    ``account_report._contract_candidate_rows``) and then the original exact
    Python token comparison, so the returned rows and semantics are unchanged.
    ``_candidates`` lets ``explain_account_period`` share one candidate scan
    with the account report; when omitted (or when the prefilter declines),
    this function queries / scans the contracts table itself.
    """

    if not _table_exists("contracts"):
        return []
    target = _norm(account_id)
    candidates: Optional[Sequence[Any]] = _candidates
    if candidates is None:
        try:
            from ifrontier.services.account_report import _contract_candidate_rows

            candidates = _contract_candidate_rows(get_connection(), account_id)
        except Exception:
            candidates = None
    if candidates is None:
        try:
            candidates = get_connection().execute(_CONTRACTS_INVOLVING_SELECT).fetchall()
        except sqlite3.Error:
            return []
    out = []
    for row in candidates:
        tokens: set = set()
        creator = _norm(row["creator_id"])
        if creator:
            tokens.add(creator)
        for field in ("parties_json", "required_signers_json", "invited_parties_json", "signed_parties_json"):
            try:
                values = json.loads(row[field] or "[]")
            except (TypeError, ValueError):
                continue
            if isinstance(values, list):
                for value in values:
                    norm = _norm(value)
                    if norm:
                        tokens.add(norm)
        if target in tokens:
            out.append(_contract_row_view(row))
    return out


def _account_rights_view(
    account_id: str,
    *,
    from_dt: Optional[datetime],
    to_dt: Optional[datetime],
    as_of_dt: Optional[datetime],
) -> Dict[str, Any]:
    account = _norm(account_id)
    events: List[Dict[str, Any]] = []
    for event in _right_events_for_account(account):
        occurred_raw = event.get("occurred_at")
        occurred = _parse_dt(occurred_raw)
        if occurred is None:
            if from_dt or to_dt or as_of_dt:
                continue
            occurred = None
        else:
            if as_of_dt is not None and occurred > as_of_dt:
                continue
            if from_dt is not None and occurred < from_dt:
                continue
            if to_dt is not None and occurred > to_dt:
                continue
        involved = any(
            _norm(event.get(field)) == account
            for field in ("from_holder", "to_holder", "holder_id", "actor_id")
        )
        if not involved:
            continue
        etype = str(event.get("event_type") or "").upper()
        holder_before = event.get("from_holder") or event.get("holder_id")
        holder_after = event.get("to_holder") or event.get("holder_id")
        holding_delta = 0
        if etype == "ISSUED":
            if _norm(event.get("to_holder") or event.get("holder_id")) == account:
                holding_delta = 1
        elif etype == "TRANSFERRED":
            if _norm(event.get("from_holder")) == account:
                holding_delta -= 1
            if _norm(event.get("to_holder")) == account:
                holding_delta += 1
        events.append(
            {
                "right_event_id": event.get("event_id"),
                "event_type": etype,
                "credential_id": event.get("credential_id"),
                "version": event.get("version"),
                "occurred_at": event.get("occurred_at"),
                "actor_id": event.get("actor_id"),
                "from_holder": event.get("from_holder"),
                "to_holder": event.get("to_holder"),
                "holder_id": event.get("holder_id"),
                "before_holder": holder_before,
                "after_holder": holder_after,
                "holding_delta": holding_delta,
                "status_after": _right_status_after_event(etype),
            }
        )
    by_credential: Dict[str, Dict[str, Any]] = {}
    for event in events:
        cid = str(event["credential_id"])
        item = by_credential.setdefault(
            cid,
            {
                "credential_id": cid,
                "holding_delta": 0,
                "transfers_in": 0,
                "transfers_out": 0,
                "events": [],
            },
        )
        item["holding_delta"] += int(event["holding_delta"])
        if event["event_type"] == "TRANSFERRED":
            if _norm(event.get("from_holder")) == account:
                item["transfers_out"] += 1
            if _norm(event.get("to_holder")) == account:
                item["transfers_in"] += 1
        item["events"].append(event["right_event_id"])
    return {
        "events": events,
        "transfers": [event for event in events if event["event_type"] == "TRANSFERRED"],
        "by_credential": dict(sorted(by_credential.items())),
        "note": "只列出持有、转让、锁定、核销等事件中涉及本账户的凭证；其他账户的凭证不可见。",
    }


def _validate_evidence_dict(value: Any, *, name: str, amount_key: str) -> Tuple[float, str]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    amount = _finite(value.get(amount_key))
    if amount is None or amount < 0:
        raise ValueError(f"{name}.{amount_key} must be a finite number >= 0")
    source = str(value.get("source") or "").strip()
    if not source:
        raise ValueError(f"{name}.source is required")
    return float(amount), source


def explain_account_period(
    account_id: str,
    *,
    observer: str,
    from_at: Any = None,
    to_at: Any = None,
    as_of: Any = None,
    liquidity_evidence: Optional[Dict[str, Any]] = None,
    next_payment_evidence: Optional[Dict[str, Any]] = None,
    include_account_report: bool = True,
) -> Dict[str, Any]:
    """Explain one account's period changes and reconcile cash to the ledger.

    * ``from_at`` / ``to_at`` / ``as_of`` filter ledger entries by economic
      time (event occurred_at where linked; wall-clock fallback is labelled).
    * Closing cash is taken from the current snapshot only for a current,
      open-ended period.  A historical cutoff never uses today's snapshot as
      the historical closing balance.
    * Occupancy/freeze evidence is not modelled in this system.  A liquidity
      gap is only computed when the caller supplies explicitly-labelled
      evidence; otherwise the gap stays ``unknown``.
    """

    explanation = "account_period"
    if as_of is not None and _parse_dt(as_of) is None:
        raise ValueError("invalid as_of")
    if from_at is not None and _parse_dt(from_at) is None:
        raise ValueError("invalid from_at")
    if to_at is not None and _parse_dt(to_at) is None:
        raise ValueError("invalid to_at")
    account = _norm(account_id)
    # Only the account's owner/controller may read its private period view
    # (user:<name> for itself; project:<name> for user:<name> and itself).
    # The same generic denial is returned for unauthorised and missing targets.
    if not account or not account_readable_by(observer, account):
        return _denial(explanation, observer, as_of=as_of)
    try:
        snapshot = get_snapshot(account)
    except Exception:
        return _denial(explanation, observer, as_of=as_of)
    closing_cash = _finite(snapshot.cash)
    if closing_cash is None:
        return _denial(explanation, observer, as_of=as_of)
    as_of_dt = _parse_dt(as_of) if as_of is not None else None
    from_dt = _parse_dt(from_at) if from_at is not None else None
    to_dt = _parse_dt(to_at) if to_at is not None else None
    reference_now = as_of_dt or economic_now()

    raw_entries = _ledger_entries_for_account(account)
    by_event, by_settlement = _event_economic_time_maps_for_event_ids(
        [entry.get("event_id") for entry in raw_entries]
    )
    decorated: List[Dict[str, Any]] = []
    for entry in raw_entries:
        timing = _entry_timing(entry, by_event, by_settlement)
        decorated.append({**entry, **timing})

    def order_key(entry: Dict[str, Any]) -> Tuple[datetime, int]:
        dt = entry.get("economic_dt")
        if dt is None:
            dt = datetime.min.replace(tzinfo=timezone.utc)
        return (dt, int(entry.get("ledger_order") or 0))

    decorated.sort(key=order_key)

    # Closing snapshot is only valid for an open-ended current view.
    closing_from_snapshot = bool(
        as_of_dt is None and (to_dt is None or to_dt >= reference_now)
    )
    closing_known = closing_from_snapshot
    all_cash_delta = sum(entry["delta"] for entry in decorated if entry["asset_type"] == "CASH")
    opening_all_implied: Optional[float] = (
        float(closing_cash - all_cash_delta) if closing_known else None
    )
    running: Dict[str, float] = {}
    if closing_known:
        current = float(opening_all_implied)  # type: ignore[arg-type]
        for entry in decorated:
            current += float(entry["delta"])
            running[entry["entry_id"]] = current

    included: List[Dict[str, Any]] = []
    excluded_time_unknown = 0
    for entry in decorated:
        econ_dt = entry.get("economic_dt")
        if as_of_dt is not None:
            if econ_dt is None:
                excluded_time_unknown += 1
                continue
            if econ_dt > as_of_dt:
                continue
        if from_dt is not None:
            if econ_dt is None:
                excluded_time_unknown += 1
                continue
            if econ_dt < from_dt:
                continue
        if to_dt is not None:
            if econ_dt is None:
                excluded_time_unknown += 1
                continue
            if econ_dt > to_dt:
                continue
        included.append(entry)

    # Flows grouped by settlement/event id, maintaining ledger/commit order.
    flows_map: Dict[str, Dict[str, Any]] = {}
    # Earliest order key per event_id.  ``included`` is already sorted by
    # ``order_key``, so the first time an event appears is its minimum; we
    # still track the minimum explicitly so the final ordering is exactly the
    # previous ``min(order_key(entry) for entry in included if ...)`` key
    # without rescanning ``included`` for every flow (O(N + F log F)).
    first_order: Dict[str, Tuple[datetime, int]] = {}
    for entry in included:
        key = str(entry.get("event_id") or "")
        flow = flows_map.get(key)
        entry_order = order_key(entry)
        if flow is None:
            flow = {
                "event_id": key,
                "economic_at": entry.get("economic_at"),
                "time_basis": entry.get("time_basis"),
                "delta_cash": 0.0,
                "delta_by_asset": {},
                "entry_ids": [],
                "entry_count": 0,
                "_last_order": entry.get("ledger_order"),
            }
            flows_map[key] = flow
            first_order[key] = entry_order
        elif entry_order < first_order[key]:
            first_order[key] = entry_order
        flow["delta_cash"] += float(entry["delta"]) if entry["asset_type"] == "CASH" else 0.0
        asset_key = entry["asset_type"] if entry["asset_type"] == "CASH" else f"{entry['asset_type']}:{entry['symbol']}"
        flow["delta_by_asset"][asset_key] = flow["delta_by_asset"].get(asset_key, 0.0) + float(entry["delta"])
        flow["entry_ids"].append(entry["entry_id"])
        flow["entry_count"] += 1
        flow["_last_order"] = entry.get("ledger_order")
    flows: List[Dict[str, Any]] = []
    for flow in flows_map.values():
        balance_after = None
        if closing_known and flow["entry_ids"]:
            last_id = flow["entry_ids"][-1]
            balance_after = running.get(last_id)
        flows.append(
            {
                "event_id": flow["event_id"],
                "economic_at": flow["economic_at"],
                "time_basis": flow["time_basis"],
                "delta_cash": flow["delta_cash"],
                "delta_by_asset": dict(sorted(flow["delta_by_asset"].items())),
                "entry_ids": flow["entry_ids"],
                "entry_count": flow["entry_count"],
                "balance_after_cash": balance_after,
            }
        )
    # Stable order: each flow sits at its earliest entry's order_key, exactly
    # as before, but from the precomputed map rather than an O(F x N) rescan.
    flows.sort(
        key=lambda flow: first_order.get(
            flow["event_id"],
            (datetime.min.replace(tzinfo=timezone.utc), 0),
        )
    )

    # Aggregate changes by asset.
    changes_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for entry in included:
        key = (entry["asset_type"], entry["symbol"])
        item = changes_map.setdefault(
            key,
            {
                "asset_type": entry["asset_type"],
                "symbol": entry["symbol"],
                "unit": _unit_for(entry["asset_type"]),
                "delta": 0.0,
                "inflow": 0.0,
                "outflow": 0.0,
                "entry_count": 0,
            },
        )
        delta = float(entry["delta"])
        item["delta"] += delta
        if delta > 0:
            item["inflow"] += delta
        elif delta < 0:
            item["outflow"] += -delta
        item["entry_count"] += 1
    changes = [
        {
            "asset_type": item["asset_type"],
            "symbol": item["symbol"],
            "delta": item["delta"],
            "inflow": item["inflow"],
            "outflow": item["outflow"],
            "entry_count": item["entry_count"],
            "unit": item["unit"],
        }
        for _, item in sorted(changes_map.items())
    ]
    cash_change = next(
        (item for item in changes if item["asset_type"] == "CASH" and item["symbol"] == "CASH"),
        None,
    )
    cash_delta_period = float(cash_change["delta"]) if cash_change is not None else 0.0

    # Period opening/closing for cash (ledger-implied; opening funds are not recorded).
    cash_entries_included = [entry for entry in included if entry["asset_type"] == "CASH"]
    opening_period_implied: Optional[float] = None
    if closing_known:
        if cash_entries_included:
            first = cash_entries_included[0]
            if first["entry_id"] in running:
                opening_period_implied = running[first["entry_id"]] - float(first["delta"])
        else:
            opening_period_implied = closing_cash
    cash_closing = closing_cash if closing_known else None
    cash_identity_holds: Optional[bool] = None
    if opening_period_implied is not None and cash_closing is not None:
        cash_identity_holds = abs(
            (opening_period_implied + cash_delta_period) - cash_closing
        ) <= max(1e-6, abs(cash_closing) * 1e-9)
    reconciliation = {
        "cash_delta_period": cash_delta_period,
        "cash_opening_implied": opening_period_implied,
        "cash_closing": cash_closing,
        "cash_identity_holds": cash_identity_holds,
        "closing_from_current_snapshot": closing_known,
        "opening_basis": (
            "implied: cash closing - all recorded ledger cash deltas; account initial funding and direct writes are not in ledger"
        ),
        "note": (
            "期初余额为按账本倒推的值，不是经审计期初；accounts 初始资金与直接改账通常不在 ledger_entries 中。"
            if closing_known
            else "历史截止点不使用当前快照作为期末余额；期末与期初现金未知。"
        ),
    }

    # Key turn: first sign reversal; otherwise largest single entry.
    key_pool = cash_entries_included if cash_entries_included else included
    key_entry: Optional[Dict[str, Any]] = None
    if key_pool:
        previous_sign = 0
        reversal = None
        for index, entry in enumerate(key_pool):
            delta = float(entry["delta"])
            sign = 1 if delta > _EPS else (-1 if delta < -_EPS else 0)
            if sign == 0:
                continue
            if previous_sign != 0 and sign != previous_sign:
                reversal = (index, entry)
                break
            previous_sign = sign
        chosen = reversal or max(
            enumerate(key_pool), key=lambda pair: abs(float(pair[1]["delta"]))
        )
        idx, entry = chosen
        reason = "sign_reversal" if reversal is not None else "largest_single_entry"
        key_asset = entry["asset_type"]
        key_symbol = entry["symbol"]
        same_asset = [
            item
            for item in included
            if item["asset_type"] == key_asset and item["symbol"] == key_symbol
        ]
        total_same_asset = sum(float(item["delta"]) for item in same_asset)
        rest_total = total_same_asset - float(entry["delta"])
        rest_count = len(same_asset) - 1
        key_entry = {
            "entry_id": entry["entry_id"],
            "event_id": entry["event_id"],
            "asset_type": key_asset,
            "symbol": key_symbol,
            "delta": float(entry["delta"]),
            "unit": _unit_for(key_asset),
            "index_in_period_entries": idx,
            "economic_at": entry.get("economic_at"),
            "time_basis": entry.get("time_basis"),
            "reason": reason,
            "balance_after_cash": running.get(entry["entry_id"]) if key_asset == "CASH" else None,
            "same_asset_total_delta": total_same_asset,
            "rest_entry_count": rest_count,
            "rest_total": rest_total,
            "reconciles": abs((float(entry["delta"]) + rest_total) - total_same_asset) <= 1e-6,
        }

    # Rights.
    rights_block = _account_rights_view(
        account, from_dt=from_dt, to_dt=to_dt, as_of_dt=as_of_dt
    )
    rights_used_events = [
        event
        for event in rights_block["events"]
        if event["event_type"] == "USED"
    ]

    # Contract/obligation link.  One raw-text candidate scan is shared by the
    # pending-rule lookup below and by the account report reference; both still
    # apply their own exact token parsing to the candidates.
    contract_candidates: Optional[Sequence[Any]]
    try:
        from ifrontier.services.account_report import _contract_candidate_rows

        contract_candidates = _contract_candidate_rows(get_connection(), account)
    except Exception:
        contract_candidates = None
    contract_rows = _contracts_involving_account(account, _candidates=contract_candidates)
    pending_rules: List[Dict[str, Any]] = []
    for contract_row in contract_rows:
        if str(contract_row.get("status") or "").upper() != "ACTIVE":
            continue
        cid = str(contract_row.get("contract_id") or "")
        try:
            contract_explanation = explain_contract(cid, observer=account, as_of=as_of)
        except Exception:
            continue
        if contract_explanation.get("status") != "ok":
            continue
        for item in contract_explanation.get("pending_rules") or []:
            pending_rules.append({"contract_id": cid, **item})
    account_report_ref: Dict[str, Any]
    if include_account_report:
        try:
            from ifrontier.services.account_report import build_account_report

            report = build_account_report(
                account,
                now=reference_now,
                _contract_candidates=contract_candidates,
            )
            account_report_ref = {
                "available": True,
                "cash_balance": report.get("cash", {}).get("balance"),
                "asset_side_total_reference_value": report.get("asset_side", {}).get("total_reference_value"),
                "asset_side_complete": report.get("asset_side", {}).get("complete"),
                "obligations_status": report.get("obligations", {}).get("status"),
                "guarantees_status": report.get("guarantees", {}).get("status"),
                "net_worth_status": report.get("net_worth", {}).get("status"),
                "contract_involving_account": (report.get("obligations", {}).get("contract_inventory") or {}).get("involving_account"),
                "active_contract_involving_account": (report.get("obligations", {}).get("contract_inventory") or {}).get("active_involving_account"),
                "warning_codes": sorted({str(w.get("code")) for w in report.get("warnings") or []}),
                "note": "复用现有账户报告的口径/不可知项；该报告是读取时快照，不是历史快照。",
            }
        except Exception as exc:
            account_report_ref = {"available": False, "reason": type(exc).__name__}
    else:
        account_report_ref = {"available": False, "reason": "not_requested"}

    # Liquidity / occupancy evidence.  There is no system occupancy model, so
    # a gap is only computed for explicitly supplied, labelled evidence.
    model_available = False
    try:
        from ifrontier.services.account_report import RESERVATION_MODEL_AVAILABLE

        model_available = bool(RESERVATION_MODEL_AVAILABLE)
    except Exception:
        model_available = False
    available_cash: Optional[float] = None
    unavailable_cash: Optional[float] = None
    liquidity_status = "unknown"
    liquidity_basis: Optional[str] = None
    liquidity_source: Optional[str] = None
    next_payment: Optional[float] = None
    next_payment_source: Optional[str] = None
    gap: Optional[float] = None
    gap_reported = False
    liquidity_notes: List[str] = []
    if liquidity_evidence is not None:
        unavailable_cash, liquidity_source = _validate_evidence_dict(
            liquidity_evidence, name="liquidity_evidence", amount_key="unavailable_cash"
        )
        liquidity_basis = "caller_supplied_evidence_not_system_recorded"
        if closing_known:
            available_cash = float(closing_cash - unavailable_cash)
            liquidity_status = "conditional_on_supplied_evidence"
            liquidity_notes.append(
                "占用金额来自调用者明确提供的证据，本模块未从账户/合约/权利记录中验证；"
                "当前系统没有冻结/预留表。"
            )
        else:
            liquidity_status = "unknown_closing_balance"
            liquidity_notes.append("历史截止点缺少期末现金；不能用当前余额计算可用资金。")
    if next_payment_evidence is not None:
        next_payment, next_payment_source = _validate_evidence_dict(
            next_payment_evidence, name="next_payment_evidence", amount_key="amount"
        )
    if available_cash is not None and next_payment is not None:
        gap = max(0.0, next_payment - available_cash)
        gap_reported = True
    elif liquidity_evidence is None:
        liquidity_status = "unknown"
        liquidity_notes.append(
            "没有冻结/预留/占用证据；系统也没有占用模型（account_report.RESERVATION_MODEL_AVAILABLE="
            f"{model_available}）。不根据余额推断可用资金或缺口。"
        )
    liquidity = {
        "status": liquidity_status,
        "model_available": model_available,
        "cash_balance": closing_cash if closing_known else None,
        "unavailable_cash": unavailable_cash,
        "available_cash": available_cash,
        "next_payment": next_payment,
        "gap_vs_next_payment": gap,
        "gap_reported": gap_reported,
        "evidence_basis": liquidity_basis,
        "evidence_source": liquidity_source,
        "next_payment_source": next_payment_source,
        "system_recorded": False,
        "notes": liquidity_notes,
    }

    # Known & unknown obligations.
    unknowns: List[Dict[str, Any]] = []

    def add_unknown(code: str, message: str) -> None:
        if not any(item.get("code") == code for item in unknowns):
            unknowns.append({"code": code, "message": message})

    add_unknown(
        "reservation_model_absent",
        "系统没有冻结/预留/占用模型；可用资金与确定性付款缺口只能保持 unknown（除非显式标注的假设证据）。",
    )
    add_unknown(
        "opening_balance_not_recorded",
        "账户初始资金/直接改账不在 ledger；期初余额为倒推值，不是经审计期初。",
    )
    add_unknown(
        "independent_debt_not_modeled",
        "系统没有独立债务、原债余额、担保或抵销模型；不能从余额或流水推断仍欠款。",
    )
    if excluded_time_unknown:
        add_unknown(
            "ledger_time_unknown_excluded",
            f"有 {excluded_time_unknown} 笔分录缺少可归属的经济时间，在历史范围过滤中被排除；覆盖不完整。",
        )
    if rights_block["events"] and not rights_used_events:
        add_unknown(
            "right_use_not_evidenced",
            "看到权利签发/转让事件，但没有 USED/核销事件；持有或转让不等于已使用。",
        )
    if not contract_rows:
        add_unknown(
            "account_not_linked_to_contracts",
            "该账户不是任何合约的当事人/签署人/创建者；合约义务未与该账户关联，独立债务与保证未知。",
        )
    obligations = {
        "known": [
            {
                "kind": "executed_ledger_changes",
                "note": "已提交分录见 changes/flows；它们证明发生过的资产变动，不自动构成利润、债务清偿或未来义务。",
            },
            *pending_rules,
        ],
        "pending_rules": pending_rules,
        "independent_debt": {
            "status": "unknown",
            "amount": None,
            "claim": "not_asserted",
            "reason": "系统没有独立债务、原债余额、担保或抵销模型。",
        },
        "guarantees": {
            "status": "unknown",
            "amount": None,
            "reason": "系统没有担保/抵押/或有承诺模型；不从条款标题或备注推断。",
        },
        "reservations": {
            "status": "unknown",
            "amount": None,
            "reason": "系统没有冻结/预留/占用模型。",
        },
        "account_report_reference": account_report_ref,
        "unknown": unknowns,
    }

    # Summary.
    parts: List[str] = [f"账户 {account} 期间："]
    if included:
        asset_texts = []
        for item in changes:
            label = "CASH" if item["asset_type"] == "CASH" else f"{item['asset_type']}:{item['symbol']}"
            asset_texts.append(f"{label} 净变化 {_fmt(item['delta'])} {item['unit']}")
        parts.append(
            f"{len(flows)} 个业务事件、{len(included)} 笔分录；"
            + "；".join(asset_texts)
            + "。"
        )
        if cash_change is not None:
            parts.append(
                f"其中现金流入 {_fmt(cash_change['inflow'])}、流出 {_fmt(cash_change['outflow'])}、"
                f"净变化 {_fmt(cash_change['delta'])} 信用点。"
            )
        if key_entry is not None:
            parts.append(
                f"关键转折为第 {key_entry['index_in_period_entries'] + 1} 笔分录"
                f"（{_fmt(key_entry['delta'])} {key_entry['unit']}，"
                f"{'方向反转' if key_entry['reason'] == 'sign_reversal' else '最大单笔'}，"
                f"事件 {key_entry['event_id']}）；其余 {key_entry['rest_entry_count']} 笔同资产合计 "
                f"{_fmt(key_entry['rest_total'])}，与同资产合计 {_fmt(key_entry['same_asset_total_delta'])} 对平。"
            )
        if cash_identity_holds is not None:
            parts.append(
                f"现金对账：隐含期初 {_fmt(opening_period_implied)} + 期间现金变化 {_fmt(cash_delta_period)} "
                f"= 期末 {_fmt(cash_closing)}（{'成立' if cash_identity_holds else '不成立'}）；"
                "期初为倒推值。"
            )
    else:
        parts.append("没有符合范围的账本分录；不能据此声称没有其他资金变动（初始资金/直接改账不在账本）。")
    if rights_block["events"]:
        rights_parts = []
        for cid, item in rights_block["by_credential"].items():
            rights_parts.append(
                f"{cid} 持有净变化 {item['holding_delta']}（转入 {item['transfers_in']}、转出 {item['transfers_out']}）"
            )
        parts.append("权利变化：" + "；".join(rights_parts) + "；权利不按现金累加。" + ("未见 USED 事件。" if not rights_used_events else "存在 USED 事件。"))
    if liquidity["status"] == "unknown":
        parts.append("占用/冻结证据缺失：不判断可用资金或下一笔付款缺口。")
    elif liquidity["gap_reported"]:
        parts.append(
            f"在明确假设下：现金 {_fmt(liquidity['cash_balance'])} − 占用 {_fmt(liquidity['unavailable_cash'])} "
            f"= 可用 {_fmt(liquidity['available_cash'])}；下一笔付款 {_fmt(liquidity['next_payment'])}；"
            f"缺口 {_fmt(liquidity['gap_vs_next_payment'])}（假设证据，不是系统占用记录）。"
        )
    elif liquidity["status"] == "conditional_on_supplied_evidence":
        parts.append("在明确假设下给出占用后可用资金；没有下一笔确定付款证据，不报缺口。")
    if pending_rules:
        parts.append(f"已知附条件待执行规则 {len(pending_rules)} 条（尚未成立应付）。")
    summary = "".join(parts)

    evidence: List[Dict[str, Any]] = [
        {
            "kind": "account_snapshot",
            "account_id": account,
            "cash": closing_cash,
            "observed": "current read-time snapshot",
        }
    ]
    for entry in included:
        evidence.append(
            {
                "kind": "ledger_entry",
                "entry_id": entry["entry_id"],
                "account_id": entry["account_id"],
                "asset_type": entry["asset_type"],
                "symbol": entry["symbol"],
                "delta": entry["delta"],
                "event_id": entry["event_id"],
                "economic_at": entry.get("economic_at"),
                "time_basis": entry.get("time_basis"),
            }
        )
    for event in rights_block["events"]:
        evidence.append(
            {
                "kind": "right_event",
                "event_id": event.get("right_event_id"),
                "event_type": event.get("event_type"),
                "credential_id": event.get("credential_id"),
                "occurred_at": event.get("occurred_at"),
            }
        )
    if liquidity_evidence is not None:
        evidence.append(
            {
                "kind": "caller_supplied_liquidity_evidence",
                "source": liquidity_source,
                "unavailable_cash": unavailable_cash,
                "system_recorded": False,
            }
        )
    if next_payment_evidence is not None:
        evidence.append(
            {
                "kind": "caller_supplied_next_payment_evidence",
                "source": next_payment_source,
                "amount": next_payment,
                "system_recorded": False,
            }
        )

    closing_missing = not closing_known
    ledger_complete = bool((not excluded_time_unknown) and ((not closing_known) or cash_identity_holds is not False))
    missing: List[str] = []
    if closing_missing:
        missing.append("closing_balance_at_cutoff_unknown")
    if excluded_time_unknown:
        missing.append("ledger_time_unknown")
    if liquidity_evidence is None:
        missing.append("occupancy_evidence")
    coverage = {
        "complete": bool(ledger_complete and liquidity_evidence is not None and next_payment_evidence is not None),
        "ledger_reconciliation_complete": ledger_complete,
        "available_funds_complete": bool(liquidity_evidence is not None and next_payment_evidence is not None),
        "full_historical_evidence": bool(
            as_of_dt is None
            and closing_known
            and not excluded_time_unknown
            and all(entry.get("economic_dt") is not None for entry in included)
        ),
        "degraded": bool(closing_missing or excluded_time_unknown),
        "missing": missing,
        "notes": [
            "占用/冻结模型不存在；缺口只有在调用者提供明确标注的证据时才会计算。",
            "账户初始资金与直接改账不在 ledger；期初为倒推值。",
            "账本 created_at 是墙钟；经济时间优先由 events.occurred_at（event_id 或 settlement_event_id）映射。",
        ],
    }

    return {
        "schema": SCHEMA_VERSION,
        "explanation": "account_period",
        "audience": "private",
        "observer": str(observer),
        "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
        "status": "ok",
        "summary": summary,
        "target": {
            "account_id": account,
            "from_at": _iso(from_dt) if from_dt is not None else None,
            "to_at": _iso(to_dt) if to_dt is not None else None,
            "as_of": _iso(as_of_dt) if as_of_dt is not None else None,
        },
        "changes": changes,
        "flows": flows,
        "entries": [
            {
                "entry_id": entry["entry_id"],
                "event_id": entry["event_id"],
                "account_id": entry["account_id"],
                "asset_type": entry["asset_type"],
                "symbol": entry["symbol"],
                "delta": entry["delta"],
                "unit": _unit_for(entry["asset_type"]),
                "economic_at": entry.get("economic_at"),
                "time_basis": entry.get("time_basis"),
                "ledger_order": entry.get("ledger_order"),
                "recorded_at": entry.get("recorded_at"),
                "balance_after_cash": running.get(entry["entry_id"]) if entry["asset_type"] == "CASH" else None,
            }
            for entry in included
        ],
        "key_entry": key_entry,
        "reconciliation": reconciliation,
        "rights": rights_block,
        "obligations": obligations,
        "liquidity": liquidity,
        "account_report_reference": account_report_ref,
        "claims": {
            "can_claim_cash_delta": cash_change is not None,
            "can_claim_available_cash": liquid_claim_available(liquidity, closing_known),
            "can_claim_liquidity_gap": bool(gap_reported and liquidity_basis is not None),
            "can_claim_right_used": bool(rights_used_events),
            "can_claim_still_owed": False,
            "basis": "ledger entries + current snapshot; occupancy only when explicitly supplied",
        },
        "unknowns": unknowns,
        "evidence": evidence,
        "coverage": coverage,
    }


def liquid_claim_available(liquidity: Dict[str, Any], closing_known: bool) -> bool:
    return bool(closing_known and liquidity.get("status") == "conditional_on_supplied_evidence")


def compare_account_paths(
    account_id: str,
    *,
    observer: str,
    baselines: Sequence[Dict[str, Any]],
    from_at: Any = None,
    to_at: Any = None,
    as_of: Any = None,
    liquidity_evidence: Optional[Dict[str, Any]] = None,
    next_payment_evidence: Optional[Dict[str, Any]] = None,
    include_account_report: bool = True,
) -> Dict[str, Any]:
    """Actual period + caller-defined counterfactual baselines (no writes).

    Each baseline computes ``ending = opening_cash + sum(flows[].delta)`` and
    ``difference = ending - actual ending cash``.  Both actual and comparison
    are kept in separate sections; the actual section is the same ledger-based
    result as :func:`explain_account_period`.
    """

    actual = explain_account_period(
        account_id,
        observer=observer,
        from_at=from_at,
        to_at=to_at,
        as_of=as_of,
        liquidity_evidence=liquidity_evidence,
        next_payment_evidence=next_payment_evidence,
        include_account_report=include_account_report,
    )
    if actual.get("status") != "ok":
        return actual
    if not isinstance(baselines, (list, tuple)):
        raise ValueError("baselines must be a list")
    actual_ending = actual["reconciliation"].get("cash_closing")
    actual_delta = actual["reconciliation"].get("cash_delta_period")
    comparisons: List[Dict[str, Any]] = []
    for index, baseline in enumerate(baselines):
        if not isinstance(baseline, dict):
            raise ValueError("each baseline must be an object")
        label = str(baseline.get("label") or f"baseline {index + 1}")
        opening = _finite(baseline.get("opening_cash"))
        if opening is None:
            raise ValueError("baseline.opening_cash must be finite")
        raw_flows = baseline.get("flows") or []
        if not isinstance(raw_flows, list):
            raise ValueError("baseline.flows must be a list")
        flows_out = []
        for flow in raw_flows:
            if not isinstance(flow, dict):
                raise ValueError("baseline flow must be an object")
            delta = _finite(flow.get("delta"))
            if delta is None:
                raise ValueError("baseline flow delta must be finite")
            flow_label = str(flow.get("label") or "flow")
            flows_out.append({"label": flow_label, "delta": float(delta), "unit": "credit"})
        ending = float(opening) + sum(item["delta"] for item in flows_out)
        baseline_minus_actual = (
            ending - float(actual_ending) if actual_ending is not None else None
        )
        actual_advantage = (
            float(actual_ending) - ending if actual_ending is not None else None
        )
        assumptions = baseline.get("assumptions") or []
        if isinstance(assumptions, str):
            assumptions = [assumptions]
        if not isinstance(assumptions, list):
            assumptions = [str(assumptions)]
        comparisons.append(
            {
                "index": index,
                "label": label,
                "starting_point": baseline.get("starting_point"),
                "basis": baseline.get("basis") or "caller_supplied_assumption",
                "opening_cash": float(opening),
                "flows": flows_out,
                "ending_cash": ending,
                "assumptions": [str(item) for item in assumptions],
                "difference_vs_actual_ending": baseline_minus_actual,
                "actual_advantage_vs_baseline": actual_advantage,
                "difference_unit": "credit",
                "is_hypothetical": True,
                "writes_ledger": False,
        "formula": (
            "ending = opening_cash + sum(flows.delta); "
            "actual_advantage_vs_baseline = actual_ending - ending"
        ),
            }
        )
    comparison = {
        "kind": "counterfactual",
        "actual": {
            "account_id": _norm(account_id),
            "cash_delta_period": actual_delta,
            "cash_ending": actual_ending,
            "unit": "credit",
            "source": "actual ledger entries + current snapshot",
        },
        "baselines": comparisons,
        "writes_ledger": False,
        "note": "对照为调用者给定的有边界假设，不是系统事实；实际区与对照区严格分开；比较不写账、不推进时钟。",
    }
    out = dict(actual)
    out["explanation"] = "account_comparison"
    out["comparison"] = comparison
    compare_text: List[str] = []
    for item in comparisons:
        if item["actual_advantage_vs_baseline"] is None:
            compare_text.append(f"{item['label']}: 期末 {_fmt(item['ending_cash'])}（实际期末未知）")
        else:
            advantage = float(item["actual_advantage_vs_baseline"])
            actual_ending_text = _fmt(actual_ending)
            if abs(advantage) <= 1e-9:
                relation = f"实际期末 {actual_ending_text} 与假设对照相同"
            elif advantage > 0:
                relation = f"实际期末 {actual_ending_text} 较假设对照多 {_fmt(advantage)} 信用点"
            else:
                relation = f"实际期末 {actual_ending_text} 较假设对照少 {_fmt(-advantage)} 信用点"
            compare_text.append(
                f"{item['label']}: 假设期末 {_fmt(item['ending_cash'])}，{relation}"
            )
    out["summary"] = actual["summary"] + " 对照（假设、不写账）：" + "；".join(compare_text) + "。"
    return out


# ---------------------------------------------------------------------------
# Public history and role review (bluegold read-only views)
# ---------------------------------------------------------------------------
