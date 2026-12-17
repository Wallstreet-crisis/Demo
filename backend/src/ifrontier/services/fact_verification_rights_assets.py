"""RIGHT facts and asset transfer verification.

RIGHT validity/usage come from the authoritative right registry; asset
transfers are answered from the RIGHT registry for RIGHT assets and from
paired ledger entries for CASH/EQUITY, with counterparty redaction based on the
observer's account authorization.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence

from ifrontier.services import evidence_sources as ev
from ifrontier.services.evidence_sources import (
    FactQueryError,
    Period,
    SourceUnavailable,
    build_result,
    denied_result,
    make_coverage,
    make_provenance,
)
from ifrontier.services.fact_verification_core import (
    _CS,
    _CNO,
    _CNV,
    _CNF,
    _INSUF,
    _UNAVAIL,
    _NYD,
    _LEDGER_NOTE,
    _time_args,
    _clean,
    _missing_source,
    _reference_authorized,
    _ledger_moves,
)

# ---------------------------------------------------------------------------
# RIGHT facts
# ---------------------------------------------------------------------------


def _right_context(credential_id: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None, str | None]:
    try:
        row = ev.right_row(credential_id)
        events = ev.right_events(credential_id)
        return row, events, None
    except SourceUnavailable as exc:
        return None, None, str(exc)


def _right_access(
    observer: object, credential_id: str, row: Mapping[str, Any] | None,
    via_contract_id: str | None,
) -> tuple[str | None, bool]:
    """Return (view ``full``|``reference``|None, authorized_via_reference)."""
    if row is not None:
        holder = str(row.get("holder_id") or "")
        issuer = str(row.get("issuer_id") or "")
        if ev.identities_match(observer, holder) or ev.identities_match(observer, issuer):
            return "full", False
    if _reference_authorized(observer, credential_id, via_contract_id, right=True):
        return "reference", True
    return None, False


def _right_state_at(
    row: Mapping[str, Any], events: Sequence[Mapping[str, Any]], as_of: datetime
) -> dict[str, Any]:
    issued_at = None
    future_issue = False
    holder = None
    status = None
    version = 0
    used_at = used_by = locked_by = None
    last_event_version = None
    replayed = 0
    for index, raw in enumerate(events):
        t = ev.parse_iso(raw.get("occurred_at"))
        et = str(raw.get("event_type") or "").upper()
        if t is None:
            continue
        if t > as_of:
            if et == "ISSUED":
                future_issue = True
            continue
        replayed += 1
        v = int(raw.get("version") or 0)
        version = v or version
        last_event_version = v
        if et == "ISSUED":
            issued_at = t
            holder = str(raw.get("to_holder") or raw.get("holder_id") or row.get("holder_id") or "")
            status = "ACTIVE"
        elif et == "TRANSFERRED":
            holder = str(raw.get("to_holder") or holder or "")
            status = "ACTIVE"
        elif et == "LOCKED":
            status = "LOCKED"
        elif et in {"UNLOCKED", "LOCK_RELEASED"}:
            status = "ACTIVE"
        elif et == "USED":
            status = "USED"
            used_at = t
            used_by = str(raw.get("actor_id") or raw.get("holder_id") or "")
        elif et == "CANCELLED":
            status = "CANCELLED"
        elif et == "EXPIRED":
            status = "EXPIRED"
    expired_at = ev.parse_iso(row.get("expires_at"))
    lock_expiry_unknown = False
    if status is None:
        if future_issue:
            return {
                "issued": False, "status": "NOT_YET_ISSUED", "holder": None, "version": 0,
                "issued_at": None, "valid": False, "reason": "NOT_YET_ISSUED", "used_at": None,
                "used_by": None, "history_missing": False, "lock_expiry_unknown": False,
                "replayed_events": replayed,
            }
        # No issuance event at/before as_of.  Legacy rows without events can still
        # answer current validity from the row, but history is not complete.
        row_status = str(row.get("status") or "ACTIVE")
        holder = str(row.get("holder_id") or "")
        issued_at = None
        history_missing = not events
        if not history_missing and replayed == 0:
            history_missing = False  # events only exist after as_of -> not issued yet
            status = "NOT_YET_ISSUED"
        else:
            status = row_status
    else:
        history_missing = False
    if status == "LOCKED":
        current_version = int(row.get("version") or 0)
        current_status = str(row.get("status") or "")
        lock_exp = ev.parse_iso(row.get("lock_expires_at"))
        if current_status == "LOCKED" and current_version == (last_event_version or current_version) and lock_exp is not None:
            if lock_exp <= as_of:
                status = "ACTIVE"
        else:
            lock_expiry_unknown = True
    if status in {"ACTIVE", "LOCKED"} and expired_at is not None and expired_at <= as_of:
        status = "EXPIRED"
    reason = {
        "ACTIVE": "OK", "LOCKED": "LOCKED", "USED": "USED", "CANCELLED": "CANCELLED",
        "EXPIRED": "EXPIRED", "NOT_YET_ISSUED": "NOT_YET_ISSUED",
    }.get(str(status), str(status))
    valid = str(status) == "ACTIVE"
    return {
        "issued": status != "NOT_YET_ISSUED", "status": status, "holder": holder,
        "version": version or int(row.get("version") or 0), "issued_at": issued_at,
        "valid": valid, "reason": reason, "used_at": used_at, "used_by": used_by,
        "history_missing": history_missing, "lock_expiry_unknown": lock_expiry_unknown,
        "replayed_events": replayed, "expires_at": expired_at,
    }


def _right_state_view(state: Mapping[str, Any], row: Mapping[str, Any], *, full: bool) -> dict[str, Any]:
    if not full:
        return {"claim": "valid", "valid": bool(state["valid"]), "redacted": ["holder", "issuer", "subject", "expiry", "status_detail"]}
    out = {
        "credential_id": str(row.get("credential_id") or ""),
        "kind": str(row.get("kind") or ""),
        "issuer_id": str(row.get("issuer_id") or ""),
        "holder_id": state.get("holder"),
        "subject_id": str(row.get("subject_id") or ""),
        "status_at_as_of": state["status"],
        "valid": bool(state["valid"]),
        "reason": state["reason"],
        "version_at_as_of": state.get("version"),
        "issued_at": ev.iso(state.get("issued_at")) if state.get("issued_at") else None,
        "expires_at": ev.iso(state.get("expires_at")) if state.get("expires_at") else row.get("expires_at"),
        "used_at": ev.iso(state.get("used_at")) if state.get("used_at") else None,
        "used_by": state.get("used_by"),
        "history_missing": bool(state.get("history_missing")),
        "lock_expiry_unknown": bool(state.get("lock_expiry_unknown")),
    }
    return out


def _right_unavailable(observer: object, target: Mapping[str, Any], period: Period, as_of: datetime, fact_type: str, reason: str = "credential_not_found") -> dict[str, Any]:
    return build_result(
        fact_type=fact_type, observer=observer, target=target, period=period, as_of=as_of,
        status=_UNAVAIL, reason_code=reason, detail={"withheld": True}, provenance=[],
        coverage=make_coverage(scope="rights_registry", complete=False, period=period, gaps=[reason], redacted=True),
        unknowns=["no readable registered credential record exists"], summary="RIGHT record is unavailable.",
    )


def verify_right_validity(
    observer: object, *, credential_id: str, claim: str = "valid",
    via_contract_id: str | None = None, period: Mapping[str, Any] | None = None, as_of: Any = None,
) -> dict[str, Any]:
    cid = str(credential_id or "").strip()
    if not cid:
        raise FactQueryError("credential_id is required")
    claim = str(claim or "valid").strip().lower()
    if claim != "valid":
        raise FactQueryError("right_validity only supports claim='valid'")
    via = str(via_contract_id).strip() if via_contract_id else None
    as_of_dt, period_obj = _time_args(period, as_of)
    target = {"credential_id": cid, "claim": claim, "via_contract_id": via}
    row, events, error = _right_context(cid)
    if error is not None:
        return _missing_source(
            fact_type=ev.FACT_RIGHT_VALIDITY, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt, exc=SourceUnavailable(error), scope="rights_registry",
        )
    if row is None:
        view, _ = _right_access(observer, cid, None, via)
        if view is None:
            return denied_result(fact_type=ev.FACT_RIGHT_VALIDITY, observer=observer, target=target, period=period_obj, as_of=as_of_dt)
        return _right_unavailable(observer, target, period_obj, as_of_dt, ev.FACT_RIGHT_VALIDITY)
    view, via_ref = _right_access(observer, cid, row, via)
    if view is None:
        return denied_result(fact_type=ev.FACT_RIGHT_VALIDITY, observer=observer, target=target, period=period_obj, as_of=as_of_dt)
    full = view == "full"
    state = _right_state_at(row, events or [], as_of_dt)
    detail = _right_state_view(state, row, full=full)
    provenance = [make_provenance(
        source_type="right_registry", source_id=cid if full else None,
        source_identity={"credential_id": cid, "kind": str(row.get("kind") or "")},
        occurred_at=state.get("issued_at") or ev.parse_iso(row.get("expires_at")),
        observed_at=state.get("issued_at"), disclosed_at=None,
        visibility="room" if full else "restricted_reference",
        authorization_scope="right_holder_or_issuer" if full else "authorized_reference",
        version=state.get("version"),
        details=detail if full else {"valid": bool(state["valid"])},
    )]
    gaps: list[str] = []
    if state.get("history_missing"):
        gaps.append("right_event_history_missing")
    if state.get("lock_expiry_unknown"):
        gaps.append("lock_expiry_unknown_at_as_of")
    if state.get("status") == "NOT_YET_ISSUED" and state.get("issued_at") is None:
        # Issued only after as_of: at the cutoff there was no valid right.
        status = _CNV
        reason_code = "not_yet_issued_at_as_of"
        occurred = None
        claim_true = False
        unknowns: list[str] = ["credential issuance occurred after as_of"]
        summary = "The RIGHT was not valid at as_of because it had not been issued yet."
        complete = True
    elif state.get("lock_expiry_unknown") or (state.get("history_missing") and state.get("issued_at") is None and as_of_dt < ev.economic_now()):
        status = _INSUF
        reason_code = "right_history_incomplete"
        occurred = None
        claim_true = None
        unknowns = ["historical RIGHT lock/issuance state cannot be reconstructed at as_of"]
        summary = "RIGHT registry history is incomplete for the requested cutoff."
        complete = False
    elif state["valid"]:
        status, reason_code = _CS, None
        occurred = None
        claim_true = True
        unknowns = []
        summary = "The RIGHT is registered valid and usable at as_of."
        complete = not gaps
    else:
        status, reason_code = _CNV, None
        occurred = None
        claim_true = False
        unknowns = []
        summary = f"The RIGHT is registered not valid at as_of ({state['reason']})."
        complete = True
    coverage = make_coverage(
        scope="rights_registry", complete=complete, period=period_obj,
        sources=[{"name": "rights", "kind": "registry", "complete": True}, {"name": "right_events", "kind": "event_log", "complete": not bool(state.get("history_missing"))}],
        gaps=gaps, notes=["validity is a point-in-time registry state; expiry is derived from expires_at"],
        authorization_scope="right_holder_or_issuer" if full else "authorized_reference", redacted=not full,
        limits={"requested_period_ignored_for_point_in_time_state": period is not None},
    )
    return build_result(
        fact_type=ev.FACT_RIGHT_VALIDITY, observer=observer, target=target,
        period=period_obj, as_of=as_of_dt, status=status, detail=_clean(detail),
        provenance=provenance, coverage=coverage, unknowns=unknowns, summary=summary,
        occurred=occurred, claim_true=claim_true, reason_code=reason_code,
    )


def verify_right_usage(
    observer: object, *, credential_id: str, via_contract_id: str | None = None,
    period: Mapping[str, Any] | None = None, as_of: Any = None,
) -> dict[str, Any]:
    """Whether a real USED/CONSUMED registry event happened within the period."""
    cid = str(credential_id or "").strip()
    if not cid:
        raise FactQueryError("credential_id is required")
    via = str(via_contract_id).strip() if via_contract_id else None
    as_of_dt, period_obj = _time_args(period, as_of)
    target = {"credential_id": cid, "via_contract_id": via}
    row, events, error = _right_context(cid)
    if error is not None:
        return _missing_source(
            fact_type=ev.FACT_RIGHT_USAGE, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt, exc=SourceUnavailable(error), scope="rights_registry",
        )
    if row is None:
        view, _ = _right_access(observer, cid, None, via)
        if view is None:
            return denied_result(fact_type=ev.FACT_RIGHT_USAGE, observer=observer, target=target, period=period_obj, as_of=as_of_dt)
        return _right_unavailable(observer, target, period_obj, as_of_dt, ev.FACT_RIGHT_USAGE)
    view, _ = _right_access(observer, cid, row, via)
    if view is None:
        return denied_result(fact_type=ev.FACT_RIGHT_USAGE, observer=observer, target=target, period=period_obj, as_of=as_of_dt)
    full = view == "full"
    all_events = events or []
    state = _right_state_at(row, all_events, as_of_dt)
    issued_at = state.get("issued_at")
    usages = []
    for raw in all_events:
        if str(raw.get("event_type") or "").upper() != "USED":
            continue
        t = ev.parse_iso(raw.get("occurred_at"))
        if t is None or t > as_of_dt or not period_obj.includes(t):
            continue
        usages.append({
            "event_id": str(raw.get("event_id") or "") if full else None,
            "occurred_at": ev.iso(t),
            "version": int(raw.get("version") or 0),
            **({"used_by": str(raw.get("actor_id") or raw.get("holder_id") or ""), "holder_at_use": str(raw.get("holder_id") or "")} if full else {"redacted": ["used_by", "holder", "event_id"]}),
        })
    gaps: list[str] = []
    if not all_events:
        gaps.append("right_event_history_missing")
    if state.get("lock_expiry_unknown"):
        gaps.append("lock_expiry_unknown_at_as_of")
    provenance = [] if not usages else [make_provenance(
        source_type="right_event", source_id=u["event_id"] if full else None,
        source_identity={"credential_id": cid, "event_type": "USED"},
        occurred_at=ev.parse_iso(u["occurred_at"]), observed_at=ev.parse_iso(u["occurred_at"]),
        acquired_at=ev.parse_iso(u["occurred_at"]),
        visibility="room" if full else "restricted_reference",
        authorization_scope="right_holder_or_issuer" if full else "authorized_reference",
        version=u["version"], relation="original",
        details=u if full else {"used": True},
    ) for u in usages]
    coverage_sources = [{"name": "right_events", "kind": "event_log", "complete": bool(all_events)}]
    detail: dict[str, Any] = {
        "credential_id": cid, "claim": "used", "usages": usages, "count": len(usages),
        "status_at_as_of": state["status"] if full else None,
        "valid_at_as_of": bool(state["valid"]) if full else None,
        "redacted": not full,
    }
    if usages:
        status, reason_code = _CS, None
        occurred = claim_true = True
        unknowns: list[str] = []
        summary = "A real RIGHT USED/CONSUMED registry event occurred within the covered window."
        coverage = make_coverage(
            scope="rights_registry", complete=not gaps, period=period_obj, sources=coverage_sources,
            gaps=gaps, notes=["USED requires a stored right_events event; a USED row alone is not sufficient"],
            authorization_scope="right_holder_or_issuer" if full else "authorized_reference", redacted=not full,
        )
    elif not all_events:
        status, reason_code = _INSUF, "right_event_history_missing"
        occurred = claim_true = None
        unknowns = ["no registry event history is available for this credential"]
        summary = "RIGHT usage cannot be verified without registry event history."
        coverage = make_coverage(
            scope="rights_registry", complete=False, period=period_obj, sources=coverage_sources,
            gaps=gaps, authorization_scope="right_holder_or_issuer" if full else "authorized_reference", redacted=not full,
        )
    elif issued_at is not None and issued_at > as_of_dt and period_obj.requested_to is None:
        status, reason_code = _NYD, "credential_not_yet_issued_at_as_of"
        occurred = claim_true = None
        unknowns = ["the credential had not been issued at as_of"]
        summary = "The RIGHT was not yet issued at as_of; usage is not yet due."
        coverage = make_coverage(
            scope="rights_registry", complete=False, period=period_obj, sources=coverage_sources,
            gaps=["credential_not_yet_issued_at_as_of"],
            authorization_scope="right_holder_or_issuer" if full else "authorized_reference", redacted=not full,
        )
    elif period_obj.not_due:
        status, reason_code = _NYD, "period_not_elapsed"
        occurred = claim_true = None
        unknowns = ["the requested period has not fully elapsed by as_of"]
        summary = "The requested period is not yet due; no usage was observed so far."
        coverage = make_coverage(
            scope="rights_registry", complete=False, period=period_obj, sources=coverage_sources,
            gaps=["period_not_elapsed"], authorization_scope="right_holder_or_issuer" if full else "authorized_reference", redacted=not full,
        )
    else:
        status, reason_code = _CNO, None
        occurred = claim_true = False
        unknowns = []
        summary = "No USED/CONSUMED registry event occurred within the fully covered window."
        coverage = make_coverage(
            scope="rights_registry", complete=True, period=period_obj, sources=coverage_sources,
            notes=["right_events is the authoritative append-only registry history for this credential"],
            authorization_scope="right_holder_or_issuer" if full else "authorized_reference", redacted=not full,
        )
    return build_result(
        fact_type=ev.FACT_RIGHT_USAGE, observer=observer, target=target,
        period=period_obj, as_of=as_of_dt, status=status, detail=_clean(detail),
        provenance=provenance, coverage=coverage, unknowns=unknowns, summary=summary,
        occurred=occurred, claim_true=claim_true, reason_code=reason_code,
    )


# ---------------------------------------------------------------------------
# Asset transfers: RIGHT registry; CASH/EQUITY ledger
# ---------------------------------------------------------------------------


def _right_transfer_result(
    observer: object, *, credential_id: str, from_account: str | None, to_account: str | None,
    via_contract_id: str | None, period_obj: Period, as_of_dt: datetime,
) -> dict[str, Any]:
    target = {"asset_type": "RIGHT", "symbol": credential_id, "from_account": from_account, "to_account": to_account, "via_contract_id": via_contract_id}
    row, events, error = _right_context(credential_id)
    if error is not None:
        return _missing_source(
            fact_type=ev.FACT_ASSET_TRANSFER, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt, exc=SourceUnavailable(error), scope="rights_registry",
        )
    if row is None:
        view, _ = _right_access(observer, credential_id, None, via_contract_id)
        if view is None:
            return denied_result(fact_type=ev.FACT_ASSET_TRANSFER, observer=observer, target=target, period=period_obj, as_of=as_of_dt)
        return _right_unavailable(observer, target, period_obj, as_of_dt, ev.FACT_ASSET_TRANSFER)
    view, _ = _right_access(observer, credential_id, row, via_contract_id)
    if view is None:
        return denied_result(fact_type=ev.FACT_ASSET_TRANSFER, observer=observer, target=target, period=period_obj, as_of=as_of_dt)
    full = view == "full"
    all_events = events or []
    state = _right_state_at(row, all_events, as_of_dt)
    issued_at = state.get("issued_at")
    transfers: list[dict[str, Any]] = []
    for raw in all_events:
        if str(raw.get("event_type") or "").upper() != "TRANSFERRED":
            continue
        t = ev.parse_iso(raw.get("occurred_at"))
        if t is None or t > as_of_dt or not period_obj.includes(t):
            continue
        frm = str(raw.get("from_holder") or "").lower()
        to = str(raw.get("to_holder") or "").lower()
        if from_account is not None and not ev.identities_match(frm, from_account):
            continue
        if to_account is not None and not ev.identities_match(to, to_account):
            continue
        transfers.append({
            "event_id": str(raw.get("event_id") or "") if full else None,
            "occurred_at": ev.iso(t), "from_holder": frm if full else None,
            "to_holder": to if full else None, "version": int(raw.get("version") or 0),
            **({"actor_id": str(raw.get("actor_id") or "")} if full else {"redacted": ["from_holder", "to_holder", "event_id", "actor_id"]}),
        })
    provenance = [make_provenance(
        source_type="right_event", source_id=tr["event_id"] if full else None,
        source_identity={"credential_id": credential_id, "event_type": "TRANSFERRED"},
        occurred_at=ev.parse_iso(tr["occurred_at"]), observed_at=ev.parse_iso(tr["occurred_at"]),
        acquired_at=ev.parse_iso(tr["occurred_at"]),
        visibility="room" if full else "restricted_reference",
        authorization_scope="right_holder_or_issuer" if full else "authorized_reference",
        version=tr["version"], relation="original",
        details=tr if full else {"transferred": True},
    ) for tr in transfers]
    gaps: list[str] = []
    if not all_events:
        gaps.append("right_event_history_missing")
    sources = [{"name": "right_events", "kind": "event_log", "complete": bool(all_events)}]
    detail: dict[str, Any] = {
        "asset_type": "RIGHT", "symbol": credential_id,
        "from_account_filter": from_account, "to_account_filter": to_account,
        "transfers": transfers, "count": len(transfers),
        "status_at_as_of": state["status"] if full else None,
        "redacted": not full,
    }
    if transfers:
        status, reason_code = _CS, None
        occurred = claim_true = True
        unknowns: list[str] = []
        summary = "The registered RIGHT was transferred within the covered window."
        coverage = make_coverage(scope="rights_registry", complete=not gaps, period=period_obj, sources=sources, gaps=gaps, authorization_scope="right_holder_or_issuer" if full else "authorized_reference", redacted=not full)
    elif not all_events:
        status, reason_code = _INSUF, "right_event_history_missing"
        occurred = claim_true = None
        unknowns = ["no registry event history is available for this credential"]
        summary = "RIGHT transfer history is unavailable."
        coverage = make_coverage(scope="rights_registry", complete=False, period=period_obj, sources=sources, gaps=gaps, authorization_scope="right_holder_or_issuer" if full else "authorized_reference", redacted=not full)
    elif issued_at is not None and issued_at > as_of_dt and period_obj.requested_to is None:
        status, reason_code = _NYD, "credential_not_yet_issued_at_as_of"
        occurred = claim_true = None
        unknowns = ["the credential had not been issued at as_of"]
        summary = "The RIGHT was not yet issued at as_of."
        coverage = make_coverage(scope="rights_registry", complete=False, period=period_obj, sources=sources, gaps=["credential_not_yet_issued_at_as_of"], authorization_scope="right_holder_or_issuer" if full else "authorized_reference", redacted=not full)
    elif period_obj.not_due:
        status, reason_code = _NYD, "period_not_elapsed"
        occurred = claim_true = None
        unknowns = ["the requested period has not fully elapsed by as_of"]
        summary = "The requested period is not yet due; no transfer was observed so far."
        coverage = make_coverage(scope="rights_registry", complete=False, period=period_obj, sources=sources, gaps=["period_not_elapsed"], authorization_scope="right_holder_or_issuer" if full else "authorized_reference", redacted=not full)
    else:
        status, reason_code = _CNO, None
        occurred = claim_true = False
        unknowns = []
        summary = "No registered transfer of this RIGHT occurred within the fully covered window."
        coverage = make_coverage(scope="rights_registry", complete=True, period=period_obj, sources=sources, notes=["right_events registry is the authoritative room registration record for this credential"], authorization_scope="right_holder_or_issuer" if full else "authorized_reference", redacted=not full)
    return build_result(
        fact_type=ev.FACT_ASSET_TRANSFER, observer=observer, target=target,
        period=period_obj, as_of=as_of_dt, status=status, detail=_clean(detail),
        provenance=provenance, coverage=coverage, unknowns=unknowns, summary=summary,
        occurred=occurred, claim_true=claim_true, reason_code=reason_code,
    )


def verify_asset_transfer(
    observer: object, *, asset_type: str, symbol: str | None = None,
    from_account: str | None = None, to_account: str | None = None,
    via_contract_id: str | None = None, period: Mapping[str, Any] | None = None, as_of: Any = None,
) -> dict[str, Any]:
    """Whether a specified asset was transferred in the covered window.

    Coverage: RIGHT is answered from the authoritative right_events registry
    (issuer/holder full view, or result-only via a readable contract that
    references the credential).  CASH/EQUITY are answered from ledger pairs:
    the observer must be authorized for at least one named account; the
    counterparty side is withheld unless the observer may read that account.
    """
    atype = str(asset_type or "").strip().upper()
    if atype in {"STOCK", "POSITION", "POSITIONS"}:
        atype = "EQUITY"
    if atype not in {"RIGHT", "EQUITY", "CASH"}:
        raise FactQueryError("asset_type must be RIGHT, EQUITY or CASH")
    sym = str(symbol or ("CASH" if atype == "CASH" else "")).strip()
    if atype == "EQUITY":
        sym = sym.upper()
    if not sym:
        raise FactQueryError("symbol is required")
    frm = ev.normalize_account(from_account) if from_account else None
    to = ev.normalize_account(to_account) if to_account else None
    via = str(via_contract_id).strip() if via_contract_id else None
    as_of_dt, period_obj = _time_args(period, as_of)
    target = {"asset_type": atype, "symbol": sym, "from_account": frm, "to_account": to, "via_contract_id": via}
    if atype == "RIGHT":
        return _right_transfer_result(
            observer, credential_id=sym, from_account=frm, to_account=to,
            via_contract_id=via, period_obj=period_obj, as_of_dt=as_of_dt,
        )
    if frm is None and to is None:
        raise FactQueryError("at least one of from_account or to_account is required for CASH/EQUITY transfers")
    auth_from = bool(frm and ev.account_authorized(observer, frm))
    auth_to = bool(to and ev.account_authorized(observer, to))
    if not auth_from and not auth_to:
        return denied_result(
            fact_type=ev.FACT_ASSET_TRANSFER, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt,
        )
    try:
        resolver = ev.LedgerTimeResolver()
        if auth_from:
            data = _ledger_moves(frm, asset_type=atype, symbol=sym, direction="out", resolver=resolver, period=period_obj)
            moves = data["moves"]
            matches = []
            ambiguous = 0
            for m in moves:
                if to is not None:
                    if any(ev.identities_match(cp, to) for cp in m["counterparties"]):
                        matches.append(m)
                    elif m["unpaired"]:
                        ambiguous += 1
                else:
                    matches.append(m)
            mode = "payer_side"
        else:
            data = _ledger_moves(to, asset_type=atype, symbol=sym, direction="in", resolver=resolver, period=period_obj)
            matches = [
                m for m in data["moves"]
                if frm is None or any(ev.identities_match(cp, frm) for cp in m["counterparties"])
            ]
            ambiguous = 0
            mode = "recipient_side_only"
    except SourceUnavailable as exc:
        return _missing_source(
            fact_type=ev.FACT_ASSET_TRANSFER, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt, exc=exc, scope="room_ledger",
        )
    visible = {acc for acc, ok in ((frm, auth_from), (to, auth_to)) if acc and ok}
    redactions: list[str] = []
    transfer_views: list[dict[str, Any]] = []
    for m in matches:
        visible_cps = [cp for cp in m["counterparties"] if cp in visible]
        withheld = len(visible_cps) < len(m["counterparties"])
        if withheld:
            redactions.append("counterparty")
        if auth_from:
            from_vis = m["account_id"]
            to_vis = visible_cps[0] if visible_cps else None
        else:
            to_vis = m["account_id"]
            from_vis = visible_cps[0] if visible_cps else None
        item = {
            "event_id": m["event_id"], "occurred_at": ev.iso(m["occurred_at"]),
            "from": from_vis, "to": to_vis, "asset_type": atype, "symbol": sym,
            "quantity": round(m["quantity"], 9), "event_kind": m["event_kind"],
            "event_type": m["event_type"],
        }
        if withheld:
            item["counterparty_withheld"] = True
        if m["unpaired"]:
            item["recipient_not_recorded"] = True
        transfer_views.append(item)
    gaps: list[str] = []
    if data["truncated"]:
        gaps.append("ledger_scan_truncated")
    if data["unresolved"]:
        gaps.append("ledger_logical_time_unresolved")
    if mode == "payer_side" and to is not None and ambiguous:
        gaps.append("unattributed_single_entry_outflow")
    provenance = []
    for m in matches:
        visible_cps = [cp for cp in m["counterparties"] if cp in visible]
        if auth_from:
            prov_from = m["account_id"]
            prov_to = visible_cps[0] if visible_cps else None
        else:
            prov_to = m["account_id"]
            prov_from = visible_cps[0] if visible_cps else None
        provenance.append(make_provenance(
            source_type="ledger_transfer", source_id=m["event_id"],
            source_identity={"event_id": m["event_id"], "asset_type": atype, "symbol": sym},
            occurred_at=m["occurred_at"], observed_at=m["occurred_at"], acquired_at=m["occurred_at"],
            visibility="private", authorization_scope="account_owner",
            details={
                "from": prov_from, "to": prov_to,
                "quantity": round(m["quantity"], 9), "asset_type": atype, "symbol": sym,
                **({"counterparty_withheld": True} if len(visible_cps) < len(m["counterparties"]) else {}),
                **({"recipient_not_recorded": True} if m["unpaired"] else {}),
            },
        ))
    coverage_sources = [{"name": "ledger_entries", "kind": "ledger", "complete": not data["truncated"], "rows_examined": data["rows_examined"]}]
    detail: dict[str, Any] = {
        "asset_type": atype, "symbol": sym, "from_account": frm, "to_account": to,
        "view": mode, "transfers": transfer_views, "count": len(transfer_views),
        "total_quantity": round(sum(t["quantity"] for t in transfer_views), 9),
        "redacted": bool(redactions),
    }
    if transfer_views:
        status, reason_code = _CS, None
        occurred = claim_true = True
        unknowns: list[str] = []
        summary = f"The {atype} {sym} transfer occurred within the covered window."
        coverage = make_coverage(
            scope="room_ledger", complete=not gaps, period=period_obj, sources=coverage_sources,
            gaps=gaps, notes=[_LEDGER_NOTE], redacted=bool(redactions),
            authorization_scope="account_owner", limits={"redactions": sorted(set(redactions))},
        )
    elif gaps or mode == "recipient_side_only":
        if mode == "recipient_side_only" and not gaps:
            status, reason_code = _CNF, "payer_side_not_observable"
            unknowns = ["only the recipient side is authorized; payer-side unattributed records are not observable"]
            summary = "No matching receipt was found, but payer-side records are not observable; no absolute negative is claimed."
        else:
            status, reason_code = _INSUF, "evidence_incomplete"
            unknowns = ["ledger entries could not be fully placed in time or attributed"]
            summary = "Ledger evidence is incomplete for a negative transfer conclusion."
        occurred = claim_true = None
        coverage = make_coverage(
            scope="room_ledger", complete=False, period=period_obj, sources=coverage_sources,
            gaps=gaps or ["payer_side_not_observable"], notes=[_LEDGER_NOTE],
            redacted=bool(redactions), authorization_scope="account_owner",
        )
    elif period_obj.not_due:
        status, reason_code = _NYD, "period_not_elapsed"
        occurred = claim_true = None
        unknowns = ["the requested period has not fully elapsed by as_of"]
        summary = "The requested period is not yet due; no transfer was observed so far."
        coverage = make_coverage(
            scope="room_ledger", complete=False, period=period_obj, sources=coverage_sources,
            gaps=["period_not_elapsed"], notes=[_LEDGER_NOTE], authorization_scope="account_owner",
        )
    else:
        status, reason_code = _CNO, None
        occurred = claim_true = False
        unknowns = []
        summary = f"No {atype} {sym} transfer matching the request occurred within the fully covered ledger window."
        coverage = make_coverage(
            scope="room_ledger", complete=True, period=period_obj, sources=coverage_sources,
            notes=[_LEDGER_NOTE, "double-entry ledger pairs are complete for recorded account-to-account asset transfers"],
            redacted=bool(redactions), authorization_scope="account_owner",
        )
    return build_result(
        fact_type=ev.FACT_ASSET_TRANSFER, observer=observer, target=target,
        period=period_obj, as_of=as_of_dt, status=status, detail=_clean(detail),
        provenance=provenance, coverage=coverage, unknowns=unknowns, summary=summary,
        occurred=occurred, claim_true=claim_true, reason_code=reason_code,
    )
