"""Contract-performance replay and default-cause classification (P5 credit history).

Pure read-model logic: no database access, no writes, no adapter calls.  Inputs
are existing contract rows, their stored events and ledger entries.  Status is
replayed from events as of a cutoff so an old view cannot see a later
settlement/default, and a payer's recorded availability reason is only exposed
to an observer who may read that payer account (same policy as
``explanations/access.py``).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence

_TERMINAL = {"SETTLED", "DEFAULTED", "TERMINATED", "FAILED"}
_NON_CASH_REASONS = {
    "insufficient_position",
    "right_expired",
    "right_locked",
    "right_cancelled",
    "right_consumed",
    "right_not_found",
    "right_not_held",
    "unsupported_asset",
}


def _dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif value:
        text = str(value).strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(value: Any) -> str | None:
    dt = _dt(value)
    return dt.isoformat() if dt is not None else None


def _payload(event: Mapping[str, Any]) -> dict[str, Any]:
    payload = event.get("payload")
    return dict(payload) if isinstance(payload, Mapping) else {}


def _event_type(event: Mapping[str, Any]) -> str:
    return str(event.get("logical_type") or event.get("event_type") or "").strip().lower()


def _fill_ratio(payload: Mapping[str, Any]) -> float | None:
    direct = payload.get("fill_ratio")
    if isinstance(direct, (int, float)):
        return float(direct)
    evidence = payload.get("transfer_evidence")
    if isinstance(evidence, Mapping) and isinstance(evidence.get("fill_ratio"), (int, float)):
        return float(evidence["fill_ratio"])
    return None


def replay_contract_status(
    contract: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    proposals: Sequence[Mapping[str, Any]],
    *,
    as_of: datetime,
) -> dict[str, Any]:
    """Replay a contract's status from stored events at ``as_of`` (inclusive).

    Returns the derived status plus the execution/default events that carry
    evidence.  No current-row status is used unless the row was already stable
    at ``as_of`` and the event stream lacks a lifecycle transition (legacy
    archives); otherwise the state is derived from events only.
    """
    parties = [str(p).strip().lower() for p in contract.get("parties") or []]
    required = [str(p).strip().lower() for p in contract.get("required_signers") or []]
    proposal_by_id = {str(p.get("proposal_id")): p for p in proposals if isinstance(p, Mapping)}
    visible_events = [
        e for e in events if (_dt(e.get("occurred_at")) is not None and _dt(e.get("occurred_at")) <= as_of)
    ]
    visible_events.sort(key=lambda e: (_dt(e.get("occurred_at")), int(e.get("commit_order") or 0)))

    status = "DRAFT"
    status_at = _iso(contract.get("created_at"))
    status_basis = "event_replay"
    signers: set[str] = set()
    applied: list[str] = []
    executed_events: list[dict[str, Any]] = []
    default_events: list[dict[str, Any]] = []
    settled_events: list[dict[str, Any]] = []
    settlement_event_ids: list[str] = []
    fill_ratio: float | None = None
    activated_at: str | None = None
    settled_at: str | None = None
    defaulted_at: str | None = None
    proposal_approvals: dict[str, set[str]] = {}
    last_event_at: str | None = None

    def _add_sid(payload: Mapping[str, Any]) -> None:
        sid = str(payload.get("settlement_event_id") or "").strip()
        if sid and sid not in settlement_event_ids:
            settlement_event_ids.append(sid)

    for event in visible_events:
        ltype = _event_type(event)
        payload = _payload(event)
        occurred = _iso(event.get("occurred_at"))
        last_event_at = occurred
        applied.append(str(event.get("event_id") or ""))
        if ltype == "contract.created":
            status = "DRAFT"
            status_at = occurred
            status_basis = "event_replay"
        elif ltype == "contract.signed":
            signer = str(payload.get("signer") or "").strip().lower()
            if signer:
                signers.add(signer)
            if not required or set(required).issubset(signers):
                if status == "DRAFT":
                    status = "SIGNED"
                    status_at = occurred
        elif ltype == "contract.activated":
            status = "ACTIVE"
            status_at = occurred
            activated_at = occurred
        elif ltype == "contract.rule_executed":
            if payload.get("executed") is not True:
                continue
            executed_events.append(event)
            _add_sid(payload)
            fr = _fill_ratio(payload)
            if fr is not None:
                fill_ratio = fr
            when = _iso(payload.get("executed_at") or event.get("occurred_at"))
            if fr is not None and fr < 1.0 - 1e-9:
                status = "DEFAULTED"
                status_at = when
                defaulted_at = when
            elif payload.get("completes_contract") is True:
                status = "SETTLED"
                status_at = when
                settled_at = when
        elif ltype == "contract.defaulted":
            default_events.append(event)
            _add_sid(payload)
            fr = _fill_ratio(payload)
            if fr is not None:
                fill_ratio = fr
            status = "DEFAULTED"
            when = _iso(payload.get("defaulted_at") or event.get("occurred_at"))
            status_at = when
            defaulted_at = when
        elif ltype == "contract.settled":
            settled_events.append(event)
            _add_sid(payload)
            fr = _fill_ratio(payload)
            if fr is not None:
                fill_ratio = fr
            when = _iso(payload.get("settled_at") or event.get("occurred_at"))
            # Manual settle emits both ``contract.defaulted`` and ``contract.settled``
            # receipts for the same settlement when fill_ratio < 1.  A default is
            # never turned back into a settled performance by its own receipt.
            if (fr is not None and fr < 1.0 - 1e-9) or status == "DEFAULTED":
                status = "DEFAULTED"
                status_at = when
                defaulted_at = defaulted_at or when
            else:
                status = "SETTLED"
                status_at = when
                settled_at = when
        elif ltype == "contract.terminated":
            status = "TERMINATED"
            status_at = occurred
        elif ltype == "contract.proposal_approved":
            proposal_id = str(payload.get("proposal_id") or "")
            proposal = proposal_by_id.get(proposal_id)
            if proposal is None:
                continue
            approver = str(payload.get("approver") or "").strip().lower()
            approved = proposal_approvals.setdefault(proposal_id, set())
            if approver:
                approved.add(approver)
            if parties and set(parties).issubset(approved):
                ptype = str(proposal.get("proposal_type") or "").strip().upper()
                target = {"SUSPEND": "SUSPENDED", "TERMINATE": "TERMINATED", "FAIL": "FAILED"}.get(ptype)
                if target and status not in _TERMINAL:
                    status = target
                    status_at = occurred

    # Legacy archives: no lifecycle event was readable at this cutoff, but the
    # row had already reached its current status no later than as_of.  Using
    # updated_at/status_changed_at keeps a later change from leaking backwards.
    created_at = _iso(contract.get("created_at"))
    if not visible_events:
        stable_at = _iso(contract.get("status_changed_at") or contract.get("updated_at"))
        current = str(contract.get("status") or "").upper()
        if created_at and _dt(created_at) and _dt(created_at) <= as_of and current != "DRAFT" and stable_at:
            if _dt(stable_at) is not None and _dt(stable_at) <= as_of:
                status = current
                status_at = stable_at
                status_basis = "row_status_stable_at_as_of"
            else:
                status = "UNKNOWN"
                status_basis = "status_changed_after_as_of"
    elif status == "DRAFT" and contract.get("status") not in {None, "DRAFT"}:
        stable_at = _iso(contract.get("status_changed_at") or contract.get("updated_at"))
        current = str(contract.get("status") or "").upper()
        if stable_at and _dt(stable_at) is not None and _dt(stable_at) <= as_of:
            status = current
            status_at = stable_at
            status_basis = "row_status_stable_at_as_of"

    if status == "SETTLED" and fill_ratio is None and not settled_events:
        # Rule-path settlement may only be evidenced by completes_contract=True
        # and recorded ledger legs; do not fabricate fill_ratio.
        fill_ratio = None
    return {
        "status_as_of": status,
        "status_basis": status_basis,
        "status_at": status_at if _dt(status_at) is not None and _dt(status_at) <= as_of else created_at,
        "created_at": created_at,
        "activated_at_as_of": activated_at,
        "settled_at_as_of": settled_at,
        "defaulted_at_as_of": defaulted_at,
        "fill_ratio_as_of": fill_ratio,
        "last_event_at_as_of": last_event_at,
        "events_applied": applied,
        "executed_events": executed_events,
        "default_events": default_events,
        "settled_events": settled_events,
        "settlement_event_ids": settlement_event_ids,
        "status_unknown": status == "UNKNOWN",
        "lifecycle_event_count": len(visible_events),
    }


def _find_transfer_evidence(
    events: Sequence[Mapping[str, Any]],
    settlement_event_id: str | None,
) -> dict[str, Any] | None:
    candidates: list[tuple[int, dict[str, Any]]] = []
    for index, event in enumerate(events):
        payload = _payload(event)
        evidence = payload.get("transfer_evidence")
        if not isinstance(evidence, Mapping):
            continue
        if settlement_event_id and str(payload.get("settlement_event_id") or "") != settlement_event_id:
            continue
        candidates.append((index, dict(evidence)))
    if not candidates:
        return None
    # Prefer evidence that carries actual availability/shortfall records.
    for _index, evidence in reversed(candidates):
        if isinstance(evidence.get("availability"), list) or isinstance(evidence.get("shortfall_by_from"), dict):
            return evidence
    return candidates[-1][1]


def default_cause_evidence(
    replay: Mapping[str, Any],
    *,
    as_of: datetime,
) -> dict[str, Any] | None:
    """Latest default evidence (defaulted event or same-settlement execution)."""
    default_events = [e for e in replay.get("default_events") or [] if isinstance(e, Mapping)]
    if not default_events:
        return None
    event = default_events[-1]
    payload = _payload(event)
    sid = str(payload.get("settlement_event_id") or "").strip() or None
    own = payload.get("transfer_evidence")
    if isinstance(own, Mapping) and (own.get("availability") or own.get("shortfall_by_from")):
        evidence = dict(own)
    else:
        evidence = _find_transfer_evidence(list(replay.get("executed_events") or []) + list(replay.get("settled_events") or []), sid)
        if evidence is None:
            evidence = dict(own) if isinstance(own, Mapping) else None
    if evidence is None:
        return {
            "available": False,
            "fill_ratio": _fill_ratio(payload),
            "shortfall_by_from": payload.get("shortfall_by_from") if isinstance(payload.get("shortfall_by_from"), Mapping) else {},
            "settlement_event_id": sid,
            "source_event_id": str(event.get("event_id") or ""),
        }
    return {
        "available": True,
        "fill_ratio": _fill_ratio(payload) if _fill_ratio(payload) is not None else evidence.get("fill_ratio"),
        "shortfall_by_from": evidence.get("shortfall_by_from")
        if isinstance(evidence.get("shortfall_by_from"), Mapping)
        else {},
        "availability": list(evidence.get("availability") or []),
        "settlement_event_id": sid,
        "source_event_id": str(event.get("event_id") or ""),
    }


def classify_default_cause(
    evidence: Mapping[str, Any] | None,
    *,
    account_readable: Callable[[str], bool],
) -> dict[str, Any]:
    """Classify why a recorded commitment was not fully performed.

    * ``actual_funds_insufficient`` only when the observer may read the payer
      account(s) and every recorded non-ok availability reason is
      ``insufficient_cash``;
    * ``non_cash_resource_unavailable`` for position/right/unsupported-asset
      reasons;
    * ``mixed_causes`` when both kinds are recorded;
    * ``partially_disclosed`` / ``cause_not_disclosed`` when some/all payer
      accounts (and therefore their recorded reasons) are not readable;
    * ``cause_not_recorded_or_unknown`` when no cause was recorded at all.

    A missing or withheld cause is never reported as "no funds".
    """
    if not evidence:
        return {
            "classification": "cause_not_recorded_or_unknown",
            "status": "unknown",
            "basis": "no_default_event_or_evidence",
            "disclosed_causes": [],
            "undisclosed_non_ok_count": 0,
            "fill_ratio": None,
            "shortfall_by_from": {},
            "note": "No default event/evidence was readable at this cutoff; the cause of non-performance is unknown.",
        }
    availability = [item for item in evidence.get("availability") or [] if isinstance(item, Mapping)]
    fill_ratio = evidence.get("fill_ratio")
    shortfall_raw = evidence.get("shortfall_by_from") if isinstance(evidence.get("shortfall_by_from"), Mapping) else {}

    if not availability:
        return {
            "classification": "cause_not_recorded_or_unknown",
            "status": "unknown",
            "basis": "default_event_without_availability_evidence",
            "disclosed_causes": [],
            "undisclosed_non_ok_count": 0,
            "fill_ratio": fill_ratio,
            "shortfall_by_from": {},
            "note": (
                "The default event records no readable availability reason; funds insufficiency is not asserted. "
                "A recorded shortfall amount alone does not identify its cause."
            ),
        }

    disclosed: list[dict[str, Any]] = []
    disclosed_shortfall: dict[str, Any] = {}
    non_ok_total = 0
    undisclosed_non_ok = 0
    for item in availability:
        reason = str(item.get("reason") or "ok")
        if reason == "ok":
            continue
        non_ok_total += 1
        from_id = str(item.get("from") or "").strip().lower()
        readable = bool(account_readable(from_id)) if from_id else False
        if not readable:
            undisclosed_non_ok += 1
            continue
        disclosed.append(
            {
                "from_account": from_id,
                "asset_type": str(item.get("asset_type") or "").upper(),
                "symbol": str(item.get("symbol") or ""),
                "reason": reason,
                "required": item.get("required"),
                "available": item.get("available"),
                "ratio": item.get("ratio"),
            }
        )
        # Shortfall amounts are disclosed only for readable accounts.
        for account, amounts in shortfall_raw.items():
            if str(account).strip().lower() != from_id or not isinstance(amounts, Mapping):
                continue
            target = disclosed_shortfall.setdefault(from_id, {})
            for asset_symbol, quantity in amounts.items():
                if isinstance(quantity, (int, float)):
                    target[str(asset_symbol)] = float(quantity)

    reasons = {str(item["reason"]) for item in disclosed}
    cash = reasons == {"insufficient_cash"}
    non_cash = bool(reasons) and reasons.issubset(_NON_CASH_REASONS)

    if non_ok_total == 0:
        classification = "cause_not_recorded_or_unknown"
        status = "unknown"
        note = (
            "Availability records show no non-ok reason, yet fill_ratio is below 1; "
            "the recorded evidence does not identify funds insufficiency."
        )
    elif undisclosed_non_ok > 0 and not disclosed:
        classification = "cause_not_disclosed"
        status = "insufficient_permission"
        note = (
            "A non-performing payer account's availability reason is not readable by this observer; "
            "whether the shortfall was cash shortage or another resource is not disclosed."
        )
    elif undisclosed_non_ok > 0:
        classification = "partially_disclosed"
        status = "recorded"
        note = (
            "Some payer availability reasons are readable and some are withheld; "
            "only the readable causes are listed, and the overall cause may be mixed."
        )
    elif cash:
        classification = "actual_funds_insufficient"
        status = "recorded"
        note = "Every recorded non-ok availability reason is insufficient_cash on a payer account readable to this observer."
    elif non_cash:
        classification = "non_cash_resource_unavailable"
        status = "recorded"
        note = (
            "Recorded availability reasons concern unavailable positions/rights/unsupported assets, "
            "not insufficient cash."
        )
    else:
        classification = "mixed_causes"
        status = "recorded"
        note = "Recorded availability reasons mix insufficient_cash and non-cash resource unavailability."

    return {
        "classification": classification,
        "status": status,
        "basis": "transfer_evidence.availability",
        "disclosed_causes": disclosed,
        "undisclosed_non_ok_count": undisclosed_non_ok,
        "fill_ratio": fill_ratio,
        "shortfall_by_from": disclosed_shortfall,
        "note": note,
    }


def contract_subject_roles(contract: Mapping[str, Any], subject_variants: Iterable[str]) -> list[str]:
    wanted = {str(v).strip().lower() for v in subject_variants if str(v or "").strip()}
    roles: list[str] = []
    if wanted & {str(p).strip().lower() for p in contract.get("parties") or []}:
        roles.append("party")
    if wanted & {str(p).strip().lower() for p in contract.get("required_signers") or []}:
        roles.append("required_signer")
    if wanted & {str(p).strip().lower() for p in contract.get("signed_parties") or []}:
        roles.append("signer")
    if wanted & {str(p).strip().lower() for p in contract.get("invited_parties") or []}:
        roles.append("invited_party")
    if str(contract.get("creator_id") or "").strip().lower() in wanted:
        roles.append("creator")
    return roles


def _aggregate_subject_flows(
    ledger_entries: Sequence[Mapping[str, Any]],
    *,
    settlement_event_ids: Iterable[str],
    ledger_event_times: Mapping[str, str],
    subject_accounts: Iterable[str],
    account_readable: Callable[[str], bool],
    as_of: datetime,
) -> tuple[list[dict[str, Any]], int, int]:
    sids = {str(s) for s in settlement_event_ids if str(s or "").strip()}
    accounts = {str(a).strip().lower() for a in subject_accounts if str(a or "").strip()}
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    total_entries = 0
    readable_entries = 0
    for entry in ledger_entries:
        eid = str(entry.get("event_id") or "")
        if eid not in sids:
            continue
        occurred = ledger_event_times.get(eid)
        dt = _dt(occurred)
        if dt is None or dt > as_of:
            continue
        total_entries += 1
        account = str(entry.get("account_id") or "").strip().lower()
        if account not in accounts or not account_readable(account):
            continue
        readable_entries += 1
        key = (account, str(entry.get("asset_type") or "").upper(), str(entry.get("symbol") or ""))
        bucket = grouped.setdefault(
            key,
            {
                "account_id": account,
                "asset_type": key[1],
                "symbol": key[2],
                "net_delta": 0.0,
                "entry_count": 0,
                "event_ids": [],
            },
        )
        bucket["net_delta"] = round(float(bucket["net_delta"]) + float(entry.get("delta") or 0.0), 6)
        bucket["entry_count"] = int(bucket["entry_count"]) + 1
        if eid not in bucket["event_ids"]:
            bucket["event_ids"].append(eid)
    flows = [
        bucket
        for _key, bucket in sorted(grouped.items())
        if abs(float(bucket["net_delta"])) > 1e-9 or int(bucket["entry_count"]) > 0
    ]
    for item in flows:
        item["event_ids"] = sorted(item["event_ids"])
    return flows, readable_entries, total_entries


def build_contract_record(
    *,
    contract: Mapping[str, Any],
    replay: Mapping[str, Any],
    cause: Mapping[str, Any] | None,
    ledger_entries: Sequence[Mapping[str, Any]],
    ledger_event_times: Mapping[str, str],
    subject_accounts: Iterable[str],
    account_readable: Callable[[str], bool],
    subject_roles: Sequence[str],
    attestation_bindings: Sequence[Mapping[str, Any]],
    visibility: str,
    as_of: datetime,
) -> dict[str, Any]:
    """Build one observer-entitled performance record for a contract."""
    status = str(replay.get("status_as_of") or "UNKNOWN").upper()
    if status == "SETTLED":
        classification = "commitment_performed"
    elif status == "DEFAULTED":
        classification = "commitment_not_honored"
    elif status in {"ACTIVE", "SIGNED", "DRAFT"}:
        classification = "commitment_pending"
    elif status in {"TERMINATED", "FAILED", "SUSPENDED"}:
        classification = "commitment_terminated_or_suspended"
    else:
        classification = "contract_status_unknown"

    flows, readable_entries, total_entries = _aggregate_subject_flows(
        ledger_entries,
        settlement_event_ids=replay.get("settlement_event_ids") or [],
        ledger_event_times=ledger_event_times,
        subject_accounts=subject_accounts,
        account_readable=account_readable,
        as_of=as_of,
    )
    settlement_ids = list(replay.get("settlement_event_ids") or [])
    if not settlement_ids:
        payment_evidence = "no_settlement_event_recorded"
    elif total_entries <= 0:
        payment_evidence = "no_ledger_entries_linked_to_settlement_event"
    elif readable_entries <= 0:
        payment_evidence = "ledger_entries_exist_but_subject_accounts_not_readable"
    else:
        payment_evidence = "ledger_entries_linked_and_readable"

    details: dict[str, Any] = {
        "contract_id": str(contract.get("contract_id") or ""),
        "title": str(contract.get("title") or ""),
        "kind": str(contract.get("kind") or ""),
        "status_as_of": status,
        "status_basis": str(replay.get("status_basis") or ""),
        "status_at_as_of": replay.get("status_at"),
        "created_at": replay.get("created_at"),
        "activated_at_as_of": replay.get("activated_at_as_of"),
        "settled_at_as_of": replay.get("settled_at_as_of"),
        "defaulted_at_as_of": replay.get("defaulted_at_as_of"),
        "fill_ratio_as_of": replay.get("fill_ratio_as_of"),
        "settlement_event_ids": settlement_ids,
        "subject_roles": list(subject_roles),
        "cause": (
            dict(cause)
            if cause is not None
            else {
                "classification": "not_applicable",
                "status": "not_applicable",
                "note": "No default/partial-performance event was recorded at this cutoff.",
            }
        ),
        "actual_flows_as_of": flows,
        "actual_payment_evidence": payment_evidence,
        "settlement_ledger_entry_count": int(total_entries),
        "subject_readable_ledger_entry_count": int(readable_entries),
        "subject_flows_note": (
            "Only ledger legs on accounts whose controller may be read by this observer are listed; "
            "other legs remain undisclosed."
            if readable_entries < total_entries
            else "Ledger legs for the readable subject accounts, linked by settlement_event_id to event occurred_at."
        ),
        "attestation_bindings": [
            {
                "case_id": str(item.get("case_id") or ""),
                "claim_id": str(item.get("claim_id") or "") or None,
                "accept_corrections": bool(item.get("accept_corrections")),
            }
            for item in attestation_bindings
            if isinstance(item, Mapping)
        ],
        "economic_substance": {
            "status": "unknown",
            "reason": (
                "Free-form DSL contract terms are not classified into economic exposure; "
                "recorded execution is not a statement of total liability or guarantee equivalence."
            ),
        },
    }
    caveats: list[str] = []
    if classification == "commitment_not_honored":
        caveats.append(
            "fill_ratio < 1 / DEFAULTED is a recorded execution result, not a finding of bad faith or intentional deception."
        )
        cause_cls = str((cause or {}).get("classification") or "")
        if cause_cls in {"cause_not_disclosed", "partially_disclosed"}:
            caveats.append(
                "Part of the default cause is withheld because this observer may not read the payer account; "
                "no funds-shortage conclusion is drawn from the undisclosed part."
            )
    if classification == "commitment_pending":
        caveats.append(
            "The contract is not yet performed/terminated at this cutoff; its future outcome is unknown and not counted as a default."
        )
    if classification in {"commitment_terminated_or_suspended"}:
        caveats.append("Termination/suspension is not automatically classified as a broken promise; check the termination record.")
    if not flows:
        caveats.append("No readable subject-account ledger leg is recorded for the settlement events at this cutoff.")

    summary = (
        f"Contract {details['contract_id']} ({details['title']}): status at cutoff {status}; "
        f"settlement events {len(settlement_ids)}; subject roles {', '.join(subject_roles) or 'none'}."
    )
    if classification == "commitment_not_honored":
        summary += f" Recorded fill_ratio={replay.get('fill_ratio_as_of')}; cause classification={(cause or {}).get('classification')}."
    return {
        "record_id": f"contract:{details['contract_id']}",
        "record_type": "contract_performance",
        "category": "contracts",
        "classification": classification,
        "occurred_at": replay.get("status_at") or replay.get("created_at"),
        "visibility": visibility,
        "subject_role": ",".join(subject_roles) or "party",
        "summary": summary,
        "details": details,
        "sources": [
            {"kind": "contracts", "id": details["contract_id"]},
            *[{"kind": "events", "id": eid} for eid in replay.get("events_applied") or []],
        ],
        "caveats": caveats,
    }


__all__ = [
    "replay_contract_status",
    "default_cause_evidence",
    "classify_default_cause",
    "contract_subject_roles",
    "build_contract_record",
]
