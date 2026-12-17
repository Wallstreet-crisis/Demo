"""Contract execution facts and settlement evidence views.

Read-only verification of whether a contract actually performed (ledger-backed
transfers) or executed a rule, with as-of state reconstruction and coverage
gaps for legacy/partial records.  Shared contract context helpers live in
:mod:`ifrontier.services.fact_verification_core`.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from ifrontier.services import evidence_sources as ev
from ifrontier.services.evidence_sources import (
    FactQueryError,
    SourceUnavailable,
    build_result,
    denied_result,
    make_coverage,
    make_provenance,
)
from ifrontier.services.fact_verification_core import (
    _CS,
    _CNO,
    _CNF,
    _INSUF,
    _UNAVAIL,
    _NYD,
    _time_args,
    _clean,
    _missing_source,
    _contract_context,
    _reference_authorized,
    _contract_state_at,
    _collect_settlements,
    _settlement_consistency_gaps,
)

# ---------------------------------------------------------------------------
# Settlement evidence views
# ---------------------------------------------------------------------------


def _pair_ledger_entries(entries: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    negatives = [dict(e) for e in entries if float(e.get("delta") or 0.0) < 0]
    positives = [dict(e) for e in entries if float(e.get("delta") or 0.0) > 0]
    used: set[int] = set()
    legs: list[dict[str, Any]] = []
    unpaired = 0

    def make(n: Mapping[str, Any] | None, p: Mapping[str, Any] | None, q: float, bad: bool) -> dict[str, Any]:
        src = n or p or {}
        return {
            "from": str(n["account_id"]).lower() if n else None,
            "to": str(p["account_id"]).lower() if p else None,
            "asset_type": str(src.get("asset_type") or "").upper(),
            "symbol": str(src.get("symbol") or ""),
            "quantity": round(q, 9),
            "unpaired": bad,
        }

    for n in negatives:
        q = -float(n["delta"])
        match = None
        for p in positives:
            if id(p) in used:
                continue
            if (
                str(p.get("asset_type") or "").upper() == str(n.get("asset_type") or "").upper()
                and str(p.get("symbol") or "") == str(n.get("symbol") or "")
                and abs(float(p["delta"]) - q) <= 1e-6
            ):
                match = p
                break
        if match is None:
            legs.append(make(n, None, q, True))
            unpaired += 1
        else:
            used.add(id(match))
            legs.append(make(n, match, q, False))
    for p in positives:
        if id(p) not in used:
            legs.append(make(None, p, float(p["delta"]), True))
            unpaired += 1
    return legs, unpaired


def _contract_settlement_view(
    g: Mapping[str, Any], entries: Sequence[Mapping[str, Any]], *, full: bool
) -> dict[str, Any]:
    legs, unpaired = _pair_ledger_entries(entries)
    cash_total = sum(-float(e["delta"]) for e in entries if str(e.get("asset_type") or "").upper() == "CASH" and float(e["delta"]) < 0)
    actual = bool(entries)
    view: dict[str, Any] = {
        "occurred_at": ev.iso(g["occurred_at"]),
        "event_kinds": sorted(g["kinds"]),
        "rule_executed": g["executed"] is True,
        "manual_settlement_recorded": bool(g["manual_recorded"]),
        "actual_paid": actual,
        "zero_paid_verified": (not actual) and g["declared_scaled_legs"] == [],
        "ledger_unpaired_entries": unpaired,
        "fill_ratio": g["fill_ratio"],
    }
    if full:
        view.update({
            "settlement_event_id": g["settlement_event_id"],
            "rule_ids": list(g["rule_ids"]),
            "legs": legs,
            "cash_total": round(cash_total, 9),
            "declared_legs_present": g["declared_scaled_legs"] is not None,
        })
    else:
        view["redacted"] = ["settlement_event_id", "rule_ids", "legs", "amounts", "counterparties"]
    return view


# ---------------------------------------------------------------------------
# Contract execution
# ---------------------------------------------------------------------------


def verify_contract_execution(
    observer: object,
    *,
    contract_id: str,
    claim: str = "actual_performance",
    via_contract_id: str | None = None,
    period: Mapping[str, Any] | None = None,
    as_of: Any = None,
) -> dict[str, Any]:
    """Whether a contract actually performed (ledger-backed) or ran a rule.

    ``claim="actual_performance"`` (default) requires actual ledger entries for
    a settlement associated with the contract; status SETTLED alone, ``runs``
    alone or an executed rule with zero paid do not satisfy it.
    ``claim="rule_executed"`` reports rule-event execution; its detail still
    exposes actual payment separately.
    """
    cid = str(contract_id or "").strip()
    if not cid:
        raise FactQueryError("contract_id is required")
    claim = str(claim or "actual_performance").strip().lower()
    if claim not in {"actual_performance", "rule_executed"}:
        raise FactQueryError("claim must be 'actual_performance' or 'rule_executed'")
    via = str(via_contract_id).strip() if via_contract_id else None
    as_of_dt, period_obj = _time_args(period, as_of)
    target = {"contract_id": cid, "claim": claim, "via_contract_id": via}
    try:
        row, events, truncated, event_error = _contract_context(cid)
    except SourceUnavailable as exc:
        return _missing_source(
            fact_type=ev.FACT_CONTRACT_EXECUTION, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt, exc=exc, scope="contract_registry",
        )
    direct = bool(
        row is not None and ev.contract_authorized(observer, cid, row=row)
    ) or bool(row is None and events and ev.contract_authorized(observer, cid, events=events))
    reference = False
    if not direct:
        reference = _reference_authorized(observer, cid, via)
    if not direct and not reference:
        return denied_result(
            fact_type=ev.FACT_CONTRACT_EXECUTION, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt,
        )
    full = direct
    if event_error is not None or events is None:
        return _missing_source(
            fact_type=ev.FACT_CONTRACT_EXECUTION, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt, exc=SourceUnavailable(event_error or "events"), scope="contract_events",
        )
    if row is None and not events:
        return denied_result(
            fact_type=ev.FACT_CONTRACT_EXECUTION, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt,
        )

    status_at, runs_at, _events_after = _contract_state_at(row, events, as_of_dt)
    created_at = ev.parse_iso(row["created_at"]) if row is not None else None
    settlements = _collect_settlements(events, as_of_dt)
    relevant_sids = [
        sid for sid, g in settlements.items() if period_obj.includes(g["occurred_at"])
    ]
    ledger_entries: dict[str, list[dict[str, Any]]] = {}
    ledger_error: str | None = None
    for sid in relevant_sids:
        try:
            ledger_entries[sid] = ev.ledger_entries_for_event(sid)
        except SourceUnavailable as exc:
            ledger_error = str(exc)
            break

    gaps: list[str] = []
    if truncated:
        gaps.append("contract_events_truncated")
    if row is None:
        gaps.append("contract_row_missing_archive_only")
    if ledger_error:
        gaps.append("ledger_unavailable")
    consistency = _settlement_consistency_gaps(settlements, status_at, runs_at)
    gaps.extend(consistency)
    legacy_gaps = 0
    for sid in relevant_sids:
        g = settlements[sid]
        entries = ledger_entries.get(sid, [])
        if entries:
            continue
        if not (g["executed"] is True or g["manual_recorded"]):
            continue
        declared = g["declared_scaled_legs"]
        if declared is None:
            legacy_gaps += 1
        elif len(declared) > 0 and ledger_error is None:
            gaps.append("declared_legs_without_ledger_entries")
    if legacy_gaps:
        gaps.append("execution_without_ledger_or_transfer_evidence")

    in_period = [
        _contract_settlement_view(settlements[sid], ledger_entries.get(sid, []), full=full)
        for sid in relevant_sids
    ]
    actual = any(item["actual_paid"] for item in in_period)
    rule_happened = any(item["rule_executed"] for item in in_period)
    positive = actual if claim == "actual_performance" else rule_happened

    provenance: list[dict[str, Any]] = []
    for sid in relevant_sids:
        g = settlements[sid]
        entries = ledger_entries.get(sid, [])
        full_view = _contract_settlement_view(g, entries, full=full)
        provenance.append(make_provenance(
            source_type="contract_settlement",
            source_id=sid if full else None,
            source_identity={"contract_id": cid},
            occurred_at=g["occurred_at"], observed_at=g["occurred_at"],
            acquired_at=g["occurred_at"],
            visibility="room" if full else "restricted_reference",
            authorization_scope="contract_party" if full else "authorized_reference",
            details={
                "actual_paid": bool(entries),
                "rule_executed": g["executed"] is True,
                "manual_recorded": bool(g["manual_recorded"]),
                "event_kinds": sorted(g["kinds"]),
                **({"event_ids": list(g["rule_ids"]), "legs": full_view["legs"], "cash_total": full_view["cash_total"]} if full else {}),
            },
        ))

    detail: dict[str, Any] = {
        "claim": claim,
        "actual_payment_in_period": actual,
        "rule_executed_in_period": rule_happened,
        "redacted": not full,
    }
    if full:
        detail.update({
            "contract_status_current": str(row["status"]) if row is not None else None,
            "contract_status_at_as_of": status_at,
            "runs_at_as_of": runs_at,
            "settlements": in_period,
            "contract_events_considered": len(events),
        })
    else:
        detail.update({"result": "performed" if positive else "not_performed_confirmed", "withheld": ["settlement_ids", "rule_ids", "legs", "amounts", "counterparties", "terms", "status"]})

    occurred: bool | None = None
    claim_true: bool | None = None
    reason_code: str | None = None
    unknowns: list[str] = []
    coverage_sources = [
        {"name": "contract_events", "kind": "events", "complete": not truncated and event_error is None, "rows": len(events)},
        {"name": "ledger_entries", "kind": "ledger", "complete": ledger_error is None, "queried_settlements": len(relevant_sids)},
    ]
    if positive:
        occurred = True
        claim_true = True
        status = _CS
        summary = (
            "The contract actually performed with ledger-backed transfers in the covered window."
            if claim == "actual_performance"
            else "A contract rule executed within the covered window (actual payment is reported separately)."
        )
        coverage = make_coverage(
            scope="contract_execution", complete=not gaps, period=period_obj,
            sources=coverage_sources, gaps=gaps,
            notes=["raw condition reads, availability and shortfall evidence are not part of this fact result"],
            authorization_scope="contract_party" if full else "authorized_reference",
        )
    elif ledger_error:
        status = _UNAVAIL
        reason_code = "ledger_unavailable"
        unknowns = ["ledger entries are unavailable; actual payment cannot be verified"]
        summary = "Ledger evidence is unavailable; status/runs alone do not prove payment."
        coverage = make_coverage(
            scope="contract_execution", complete=False, period=period_obj,
            sources=coverage_sources, gaps=gaps,
            authorization_scope="contract_party" if full else "authorized_reference",
        )
    elif gaps or legacy_gaps:
        status = _INSUF
        reason_code = "evidence_incomplete"
        unknowns = ["execution evidence is incomplete or inconsistent with status/runs"]
        summary = "Available records cannot settle whether the contract actually performed."
        coverage = make_coverage(
            scope="contract_execution", complete=False, period=period_obj,
            sources=coverage_sources, gaps=gaps,
            authorization_scope="contract_party" if full else "authorized_reference",
        )
    elif period_obj.not_due:
        status = _NYD
        reason_code = "period_not_elapsed"
        unknowns = ["the requested period has not fully elapsed by as_of"]
        summary = "The requested period is not yet due; no occurrence was observed so far."
        coverage = make_coverage(
            scope="contract_execution", complete=False, period=period_obj,
            sources=coverage_sources, gaps=["period_not_elapsed"],
            authorization_scope="contract_party" if full else "authorized_reference",
        )
    elif (row is not None and created_at is not None and created_at > as_of_dt) or status_at in {"DRAFT", "SIGNED"}:
        status = _NYD
        reason_code = "contract_not_active_by_as_of"
        occurred = False
        claim_true = False
        unknowns = ["the contract was not active/created as of the cutoff"]
        summary = "The contract was not yet active at as_of; no actual performance occurred within the covered window."
        coverage = make_coverage(
            scope="contract_execution", complete=True, period=period_obj,
            sources=coverage_sources, notes=["contract not active at as_of"],
            authorization_scope="contract_party" if full else "authorized_reference",
        )
    elif row is None:
        status = _CNF
        reason_code = "archive_only_negative"
        unknowns = ["contract row is missing; only archived events are readable"]
        summary = "No ledger-backed performance was found in the readable archive; negative coverage is not provable."
        coverage = make_coverage(
            scope="contract_execution", complete=False, period=period_obj,
            sources=coverage_sources, gaps=["contract_row_missing_archive_only"],
            authorization_scope="authorized_reference" if reference else "contract_party",
        )
    else:
        status = _CNO
        occurred = False
        claim_true = False
        summary = "No such contract performance occurred within the fully covered window."
        coverage = make_coverage(
            scope="contract_execution", complete=True, period=period_obj,
            sources=coverage_sources,
            notes=["event log and linked ledger entries are the system of record for contract execution"],
            authorization_scope="contract_party" if full else "authorized_reference",
        )

    return build_result(
        fact_type=ev.FACT_CONTRACT_EXECUTION, observer=observer, target=target,
        period=period_obj, as_of=as_of_dt, status=status, detail=_clean(detail),
        provenance=provenance, coverage=coverage, unknowns=unknowns,
        summary=summary, occurred=occurred, claim_true=claim_true, reason_code=reason_code,
    )
