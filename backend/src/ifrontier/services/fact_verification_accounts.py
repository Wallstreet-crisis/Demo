"""Account payment facts (contract-scoped and owner ledger statement views).

Read-only verification that an account actually paid CASH within a covered
window.  A contract party without account ownership gets a result-only view;
the account owner/controller gets the full ledger-backed payment statement.
"""
from __future__ import annotations

from typing import Any, Mapping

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
    _INSUF,
    _UNAVAIL,
    _NYD,
    _LEDGER_NOTE,
    _time_args,
    _clean,
    _missing_source,
    _contract_context,
    _contract_state_at,
    _collect_settlements,
    _settlement_consistency_gaps,
    _ledger_moves,
)


# ---------------------------------------------------------------------------
# Account payment
# ---------------------------------------------------------------------------


def verify_account_payment(
    observer: object,
    *,
    account_id: str,
    to_account: str | None = None,
    contract_id: str | None = None,
    period: Mapping[str, Any] | None = None,
    as_of: Any = None,
) -> dict[str, Any]:
    """Whether ``account_id`` actually paid CASH within the period.

    Without ``contract_id`` only the account's owner/controller may verify
    (full statement view).  With ``contract_id`` a party who can read that
    contract may verify only whether this account paid **under that contract**
    (result-only: no amount, counterparty or leg details).
    """
    payer = ev.normalize_account(account_id)
    if not payer:
        raise FactQueryError("account_id is required")
    to_acc = ev.normalize_account(to_account) if to_account else None
    cid = str(contract_id or "").strip() or None
    as_of_dt, period_obj = _time_args(period, as_of)
    target = {"account_id": payer, "to_account": to_acc, "contract_id": cid}
    owner = ev.account_authorized(observer, payer)

    if cid is not None:
        try:
            row, events, truncated, event_error = _contract_context(cid)
        except SourceUnavailable as exc:
            return _missing_source(
                fact_type=ev.FACT_ACCOUNT_PAYMENT, observer=observer, target=target,
                period=period_obj, as_of=as_of_dt, exc=exc, scope="contract_registry",
            )
        contract_readable = bool(
            row is not None and ev.contract_authorized(observer, cid, row=row)
        ) or bool(row is None and events and ev.contract_authorized(observer, cid, events=events))
        if not contract_readable:
            return denied_result(
                fact_type=ev.FACT_ACCOUNT_PAYMENT, observer=observer, target=target,
                period=period_obj, as_of=as_of_dt,
            )
        if events is None:
            return _missing_source(
                fact_type=ev.FACT_ACCOUNT_PAYMENT, observer=observer, target=target,
                period=period_obj, as_of=as_of_dt, exc=SourceUnavailable(event_error or "events"),
                scope="contract_events",
            )
        full = owner
        status_at, runs_at, _ = _contract_state_at(row, events, as_of_dt)
        settlements = _collect_settlements(events, as_of_dt)
        relevant_sids = [sid for sid, g in settlements.items() if period_obj.includes(g["occurred_at"])]
        entries_by_sid: dict[str, list[dict[str, Any]]] = {}
        ledger_error: str | None = None
        for sid in relevant_sids:
            try:
                entries_by_sid[sid] = ev.ledger_entries_for_event(sid)
            except SourceUnavailable as exc:
                ledger_error = str(exc)
                break
        payments: list[dict[str, Any]] = []
        gaps: list[str] = []
        if truncated:
            gaps.append("contract_events_truncated")
        if ledger_error:
            gaps.append("ledger_unavailable")
        gaps.extend(_settlement_consistency_gaps(settlements, status_at, runs_at))
        legacy_gaps = 0
        for sid in relevant_sids:
            g = settlements[sid]
            entries = entries_by_sid.get(sid, [])
            payer_entries = [
                e for e in entries
                if str(e.get("asset_type") or "").upper() == "CASH"
                and str(e.get("account_id") or "").lower() == payer
                and float(e.get("delta") or 0.0) < -1e-12
            ]
            if not entries:
                if (g["executed"] is True or g["manual_recorded"]):
                    declared = g["declared_scaled_legs"]
                    if declared is None:
                        legacy_gaps += 1
                    elif len(declared) > 0:
                        gaps.append("declared_legs_without_ledger_entries")
                continue
            if not payer_entries:
                continue
            payees: set[str] = set()
            amount = 0.0
            unattributed = 0.0
            for e in payer_entries:
                q = -float(e["delta"])
                amount += q
                sibs = [
                    s for s in entries
                    if str(s.get("asset_type") or "").upper() == "CASH"
                    and float(s.get("delta") or 0.0) > 1e-12
                    and abs(float(s.get("delta") or 0.0) - q) <= 1e-6
                    and str(s.get("account_id") or "").lower() != payer
                ]
                if sibs:
                    payees.update(str(s.get("account_id") or "").lower() for s in sibs)
                else:
                    unattributed += q
            match = to_acc is None or any(ev.identities_match(p, to_acc) for p in payees)
            payments.append({
                "settlement_event_id": sid if full else None,
                "occurred_at": ev.iso(g["occurred_at"]),
                "amount": round(amount, 9),
                "to_accounts": sorted(payees) if full and match else (sorted(payees) if full else []),
                "unattributed_amount": round(unattributed, 9),
                "matched_to_filter": match,
                "event_kinds": sorted(g["kinds"]),
            })
        if legacy_gaps:
            gaps.append("execution_without_ledger_or_transfer_evidence")
        matched_payments = [p for p in payments if p["matched_to_filter"]]
        if ledger_error:
            status, reason_code = _UNAVAIL, "ledger_unavailable"
            occurred = claim_true = None
            unknowns = ["ledger entries are unavailable; payment cannot be verified"]
            summary = "Ledger evidence is unavailable; status/runs alone do not prove payment."
            coverage = make_coverage(scope="contract_payment", complete=False, period=period_obj, gaps=gaps, authorization_scope="contract_party" if full else "authorized_reference")
        elif matched_payments:
            status, reason_code = _CS, None
            occurred = claim_true = True
            unknowns = []
            summary = "The account actually paid under the specified contract in the covered window."
            coverage = make_coverage(
                scope="contract_payment", complete=not gaps, period=period_obj,
                sources=[{"name": "contract_events", "kind": "events", "complete": not truncated},
                         {"name": "ledger_entries", "kind": "ledger", "complete": True}],
                gaps=gaps, authorization_scope="contract_party" if full else "authorized_reference",
                redacted=not full,
            )
        elif gaps or legacy_gaps:
            status, reason_code = _INSUF, "evidence_incomplete"
            occurred = claim_true = None
            unknowns = ["contract payment evidence is incomplete or inconsistent"]
            summary = "Available contract evidence cannot settle whether this account paid under it."
            coverage = make_coverage(scope="contract_payment", complete=False, period=period_obj, gaps=gaps, authorization_scope="contract_party" if full else "authorized_reference", redacted=not full)
        elif period_obj.not_due:
            status, reason_code = _NYD, "period_not_elapsed"
            occurred = claim_true = None
            unknowns = ["the requested period has not fully elapsed by as_of"]
            summary = "The requested period is not yet due; no payment was observed so far."
            coverage = make_coverage(scope="contract_payment", complete=False, period=period_obj, gaps=["period_not_elapsed"], authorization_scope="contract_party" if full else "authorized_reference", redacted=not full)
        elif (row is not None and ev.parse_iso(row["created_at"]) is not None and ev.parse_iso(row["created_at"]) > as_of_dt) or status_at in {"DRAFT", "SIGNED"}:
            status, reason_code = _NYD, "contract_not_active_by_as_of"
            occurred = claim_true = False
            unknowns = ["the contract was not active/created as of the cutoff"]
            summary = "The contract was not yet active at as_of; no payment occurred within the covered window."
            coverage = make_coverage(scope="contract_payment", complete=True, period=period_obj, notes=["contract not active at as_of"], authorization_scope="contract_party" if full else "authorized_reference", redacted=not full)
        else:
            status, reason_code = _CNO, None
            occurred = claim_true = False
            unknowns = []
            summary = "The account did not pay under the specified contract within the fully covered window."
            coverage = make_coverage(
                scope="contract_payment", complete=True, period=period_obj,
                sources=[{"name": "contract_events", "kind": "events", "complete": True},
                         {"name": "ledger_entries", "kind": "ledger", "complete": True}],
                notes=["contract events and linked ledger entries are the system of record"],
                authorization_scope="contract_party" if full else "authorized_reference", redacted=not full,
            )
        provenance = []
        for sid in relevant_sids:
            g = settlements[sid]
            entries = entries_by_sid.get(sid, [])
            if not any(
                str(e.get("asset_type") or "").upper() == "CASH"
                and str(e.get("account_id") or "").lower() == payer
                and float(e.get("delta") or 0.0) < -1e-12
                for e in entries
            ):
                continue
            provenance.append(make_provenance(
                source_type="contract_payment",
                source_id=sid if full else None,
                source_identity={"contract_id": cid},
                occurred_at=g["occurred_at"], observed_at=g["occurred_at"], acquired_at=g["occurred_at"],
                visibility="room" if full else "restricted_reference",
                authorization_scope="account_owner_and_contract_party" if full else "authorized_reference",
                details=(
                    {"payer": payer, "paid": True, **({"payments": [p for p in payments if p["settlement_event_id"] == sid]} if full else {})}
                    if full else {"paid": bool(any(p["matched_to_filter"] for p in payments))}
                ),
            ))
        detail = {
            "account_id": payer, "claim": "paid", "contract_id": cid,
            "contract_scoped": True, "redacted": not full,
            "payments": payments if full else ([{"matched_to_filter": p["matched_to_filter"]} for p in payments] if full is False and not matched_payments else None),
        }
        if not full:
            detail = {"account_id": payer, "claim": "paid", "contract_id": cid, "paid": bool(matched_payments), "redacted": ["amounts", "counterparties", "legs", "settlement_ids", "rule_ids", "terms"]}
            provenance = [dict(item, source_id=None, details={"paid": bool(matched_payments)}) for item in provenance]
        return build_result(
            fact_type=ev.FACT_ACCOUNT_PAYMENT, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt, status=status, detail=_clean(detail),
            provenance=provenance, coverage=coverage, unknowns=unknowns,
            summary=summary, occurred=occurred, claim_true=claim_true, reason_code=reason_code,
        )

    # Non-contract-scoped: owner/controller only, full ledger statement view.
    if not owner:
        return denied_result(
            fact_type=ev.FACT_ACCOUNT_PAYMENT, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt,
        )
    try:
        account_row = ev.fetchone("SELECT account_id, cash FROM accounts WHERE account_id = ? LIMIT 1", (payer,))
        if account_row is None:
            return build_result(
                fact_type=ev.FACT_ACCOUNT_PAYMENT, observer=observer, target=target,
                period=period_obj, as_of=as_of_dt, status=_UNAVAIL, reason_code="account_not_found",
                detail={"account_id": payer, "claim": "paid"}, provenance=[],
                coverage=make_coverage(scope="room_ledger", complete=False, period=period_obj, gaps=["account_not_found"], authorization_scope="account_owner"),
                unknowns=["the authorized account record does not exist"], summary="Account record is unavailable.",
            )
        resolver = ev.LedgerTimeResolver()
        ledger = _ledger_moves(payer, asset_type="CASH", symbol="CASH", direction="out", resolver=resolver, period=period_obj)
    except SourceUnavailable as exc:
        return _missing_source(
            fact_type=ev.FACT_ACCOUNT_PAYMENT, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt, exc=exc, scope="room_ledger",
        )
    grouped: dict[str, dict[str, Any]] = {}
    for m in ledger["moves"]:
        item = grouped.setdefault(m["event_id"], {
            "event_id": m["event_id"], "occurred_at": ev.iso(m["occurred_at"]),
            "amount": 0.0, "to_accounts": set(), "single_entry": False,
            "event_kind": m["event_kind"], "event_type": m["event_type"],
        })
        item["amount"] += m["quantity"]
        if m["counterparties"]:
            item["to_accounts"].update(m["counterparties"])
        else:
            item["single_entry"] = True
    payments = []
    for item in grouped.values():
        matched = to_acc is None or any(ev.identities_match(p, to_acc) for p in item["to_accounts"])
        if not matched:
            continue
        payments.append({
            "event_id": item["event_id"],
            "occurred_at": item["occurred_at"],
            "amount": round(item["amount"], 9),
            "to_accounts": sorted(item["to_accounts"]),
            "single_entry_unattributed": bool(item["single_entry"]),
            "event_kind": item["event_kind"],
            "event_type": item["event_type"],
        })
    unattributed_in_period = any(p["single_entry_unattributed"] for p in payments) if to_acc is not None else False
    gaps: list[str] = []
    if ledger["truncated"]:
        gaps.append("ledger_scan_truncated")
    if ledger["unresolved"]:
        gaps.append("ledger_logical_time_unresolved")
    if to_acc is not None and any(
        item["single_entry"] for item in grouped.values()
    ):
        gaps.append("unattributed_single_entry_outflow")

    provenance = [
        make_provenance(
            source_type="ledger_payment", source_id=p["event_id"],
            source_identity={"event_id": p["event_id"], "account_id": payer},
            occurred_at=ev.parse_iso(p["occurred_at"]), observed_at=ev.parse_iso(p["occurred_at"]),
            acquired_at=ev.parse_iso(p["occurred_at"]),
            visibility="private", authorization_scope="account_owner",
            details={
                "from": payer, "to_accounts": p["to_accounts"], "amount": p["amount"],
                "asset_type": "CASH", "symbol": "CASH",
                "single_entry_unattributed": p["single_entry_unattributed"],
                "event_kind": p["event_kind"], "event_type": p["event_type"],
            },
        )
        for p in payments
    ]
    coverage_sources = [{"name": "ledger_entries", "kind": "ledger", "complete": not ledger["truncated"], "rows_examined": ledger["rows_examined"]}]
    if payments:
        status, reason_code = _CS, None
        occurred = claim_true = True
        unknowns: list[str] = []
        summary = "The account made the specified CASH payment(s) within the covered window."
        coverage = make_coverage(
            scope="room_ledger", complete=not gaps, period=period_obj, sources=coverage_sources,
            gaps=gaps, notes=[_LEDGER_NOTE], authorization_scope="account_owner",
        )
    elif gaps:
        status, reason_code = _INSUF, "evidence_incomplete"
        occurred = claim_true = None
        unknowns = ["ledger entries could not be fully placed in time or attributed to a recipient"]
        summary = "Ledger evidence is incomplete for a negative payment conclusion."
        coverage = make_coverage(
            scope="room_ledger", complete=False, period=period_obj, sources=coverage_sources,
            gaps=gaps, notes=[_LEDGER_NOTE], authorization_scope="account_owner",
        )
    elif period_obj.not_due:
        status, reason_code = _NYD, "period_not_elapsed"
        occurred = claim_true = None
        unknowns = ["the requested period has not fully elapsed by as_of"]
        summary = "The requested period is not yet due; no payment was observed so far."
        coverage = make_coverage(
            scope="room_ledger", complete=False, period=period_obj, sources=coverage_sources,
            gaps=["period_not_elapsed"], notes=[_LEDGER_NOTE], authorization_scope="account_owner",
        )
    else:
        status, reason_code = _CNO, None
        occurred = claim_true = False
        unknowns = []
        summary = "No recorded CASH payment by this account occurred within the fully covered ledger window."
        coverage = make_coverage(
            scope="room_ledger", complete=True, period=period_obj, sources=coverage_sources,
            notes=[_LEDGER_NOTE, "ledger entries are append-only and complete for recorded system payments since the room ledger began"],
            authorization_scope="account_owner",
        )
    detail = {
        "account_id": payer, "claim": "paid", "to_account_filter": to_acc,
        "payments": payments, "count": len(payments),
        "total_amount": round(sum(p["amount"] for p in payments), 9),
        "redacted": False,
    }
    return build_result(
        fact_type=ev.FACT_ACCOUNT_PAYMENT, observer=observer, target=target,
        period=period_obj, as_of=as_of_dt, status=status, detail=_clean(detail),
        provenance=provenance, coverage=coverage, unknowns=unknowns, summary=summary,
        occurred=occurred, claim_true=claim_true, reason_code=reason_code,
    )
