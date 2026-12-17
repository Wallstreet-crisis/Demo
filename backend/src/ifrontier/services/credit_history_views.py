"""Pure record builders for credit history (P5).

No database or service calls live here: this module turns already-authorised
source rows into neutral, observer-scoped records.  It never assigns a credit
score, ranking, good/bad label or default probability and never infers motive.

Aggregate/summary and payment/company/lifecycle builders live in
``credit_history_summary``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

SCHEMA = "credit_history.v1"

# Stable category order used for deterministic record ordering (tie-break).
_NON_COMPLETION_CONCLUSIONS = {"NO_REPORT", "INCOMPLETE"}
_PROCEDURAL_CONCLUSIONS = {"DEFAULT_PASS", "INSUFFICIENT_MATERIAL", "INCONCLUSIVE"}
_SUBSTANTIVE_CONCLUSIONS = {"FOUND", "NOT_FOUND"}

def parse_iso(value: Any) -> datetime | None:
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


def iso(value: Any) -> str | None:
    dt = parse_iso(value)
    return dt.isoformat() if dt is not None else None


def identity_variants(value: Any) -> set[str]:
    """Same alias rule as attestation/account identity handling."""
    text = str(value or "").strip().lower()
    if not text:
        return set()
    out = {text}
    if text.startswith("user:"):
        plain = text[len("user:") :]
        if plain:
            out.add(plain)
    elif ":" not in text:
        out.add(f"user:{text}")
    return out


def variants_for(values: Iterable[Any]) -> set[str]:
    out: set[str] = set()
    for value in values:
        out.update(identity_variants(value))
    return out


def normalize_identity(value: Any) -> str:
    return str(value or "").strip().lower()


# ---------------------------------------------------------------------------
# Statement / correction / withdrawal
# ---------------------------------------------------------------------------


def statement_classification(claim: Mapping[str, Any]) -> str:
    kind = str(claim.get("statement_kind") or "").upper()
    conclusion = str(claim.get("conclusion") or "").upper()
    basis = claim.get("basis") if isinstance(claim.get("basis"), Mapping) else {}
    if kind == "CORRECTION":
        if str(basis.get("basis") or "").lower() == "independent_review":
            return "judgment_overturned_by_review"
        return "voluntary_correction"
    if kind == "MISSING_REPORT" or conclusion == "NO_REPORT":
        return "service_non_completion"
    if conclusion == "INCOMPLETE":
        return "service_non_completion"
    if conclusion == "DEFAULT_PASS":
        return "procedural_default_pass"
    if conclusion == "FOUND":
        return "statement_found_in_scope"
    if conclusion == "NOT_FOUND":
        return "statement_not_found_in_scope"
    if conclusion == "INCONCLUSIVE":
        return "statement_inconclusive"
    if conclusion == "INSUFFICIENT_MATERIAL":
        return "statement_insufficient_material"
    return "statement_other"


def _safe_basis(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {}
    allowed = (
        "basis",
        "action",
        "adapter_id",
        "materials_considered",
        "conflict",
        "signals",
        "investigated",
        "caveat",
        "reviewer_id",
        "review_level",
        "correction_reason",
        "reason",
        "appeal_note",
    )
    out = {key: raw[key] for key in allowed if key in raw and raw[key] is not None}
    return out


def _claim_short_summary(claim: Mapping[str, Any], *, as_of_iso: str) -> str:
    conclusion = str(claim.get("conclusion") or "").upper()
    kind = str(claim.get("statement_kind") or "").upper()
    window = f"[{claim.get('observation_start')}, {claim.get('observation_end')})"
    head = f"{kind or 'STATEMENT'} for proposition '{claim.get('proposition_id')}' over {window}: {conclusion or 'UNKNOWN'}."
    if conclusion == "NOT_FOUND":
        return head + " No positive signal was found within the stated scope and authorised materials; this is not proof of absence beyond that scope."
    if conclusion == "FOUND":
        return head + " Evidence within the stated scope supports the proposition; the scope and authorised materials limit this statement."
    if conclusion == "DEFAULT_PASS":
        return head + " Procedural no-objection pass only; no investigation or finding about the subject was made."
    if conclusion in {"NO_REPORT", "INCOMPLETE"}:
        return head + " Procedural non-completion record only; it is not a finding about the subject."
    if conclusion == "INSUFFICIENT_MATERIAL":
        return head + " The available materials were insufficient; this is not a determination that the proposition is false or true."
    if conclusion == "INCONCLUSIVE":
        return head + " The reviewer could not determine the proposition; this is not a finding of compliance or breach."
    return head


def build_statement_record(
    claim: Mapping[str, Any],
    *,
    as_of_iso: str,
    record_visibility: str,
    subject_role: str,
    basis_mode: str,
    previous_conclusion: str | None = None,
    previous_claim_visible: bool = False,
    case_subject_is_subject: bool = False,
) -> dict[str, Any]:
    """One claim/correction notice, with as-of validity and no future fields."""
    claim_id = str(claim.get("claim_id") or "")
    kind = str(claim.get("statement_kind") or "").upper()
    conclusion = str(claim.get("conclusion") or "").upper()
    classification = statement_classification(claim)
    validity = str(claim.get("validity_status") or "").upper()
    issued_at = iso(claim.get("issued_at"))
    disclosed_raw = iso(claim.get("disclosed_at"))
    disclosed_visible = bool(disclosed_raw and parse_iso(disclosed_raw) <= parse_iso(as_of_iso))
    is_public = str(claim.get("visibility") or "").upper() == "PUBLIC" and disclosed_visible
    superseded_at = iso(claim.get("superseded_at")) if validity == "SUPERSEDED" else None
    superseded_by = claim.get("superseded_by_claim_id") if validity == "SUPERSEDED" else None
    withdrawn_at = iso(claim.get("withdrawn_at")) if validity == "WITHDRAWN" else None

    is_correction = kind == "CORRECTION"
    if is_correction:
        category = "judgment_corrections"
        record_type = "correction_statement"
    elif classification == "service_non_completion":
        category = "service_completion"
        record_type = "statement"
    else:
        category = "statements"
        record_type = "statement"

    judgment_change: dict[str, Any] | None = None
    if is_correction:
        changed = (
            previous_claim_visible
            and previous_conclusion is not None
            and previous_conclusion != conclusion
        )
        judgment_change = {
            "changed": bool(changed),
            "from_conclusion": previous_conclusion if previous_claim_visible else None,
            "to_conclusion": conclusion,
            "previous_claim_visible": bool(previous_claim_visible),
            "note": (
                "The recorded conclusion was changed by a later statement; whether the earlier judgment was an error, "
                "whether new evidence appeared and who was at fault are not determined here."
                if changed
                else "A correction statement exists; the prior conclusion is not visible in this scope or is unchanged."
            ),
        }

    details: dict[str, Any] = {
        "claim_id": claim_id,
        "case_id": str(claim.get("case_id") or ""),
        "root_claim_id": str(claim.get("root_claim_id") or ""),
        "issuer_id": str(claim.get("issuer_id") or ""),
        "signer_id": str(claim.get("signer_id") or ""),
        "statement_kind": kind,
        "conclusion": conclusion,
        "version": int(claim.get("version") or 1),
        "supersedes_claim_id": claim.get("supersedes_claim_id"),
        "corrects_claim_id": claim.get("corrects_claim_id"),
        "period_index": claim.get("period_index"),
        "observation_start": claim.get("observation_start"),
        "observation_end": claim.get("observation_end"),
        "proposition_id": claim.get("proposition_id"),
        "proposition_text": claim.get("proposition_text"),
        "protocol_version": claim.get("protocol_version"),
        "issued_at": issued_at,
        "effective_from": iso(claim.get("effective_from")) or issued_at,
        "disclosed_at_as_of": disclosed_raw if disclosed_visible else None,
        "publicly_disclosed_as_of": is_public,
        "validity_status_as_of": validity,
        "superseded_at_as_of": superseded_at,
        "superseded_by_claim_id_as_of": superseded_by,
        "withdrawn_at_as_of": withdrawn_at,
        "valid_until": iso(claim.get("valid_until")),
        "investigated": bool(claim.get("investigated")),
        "challengeable_until": iso(claim.get("challengeable_until")),
        "basis": _safe_basis(claim.get("basis")),
        "public_summary": str(claim.get("public_summary") or ""),
        "view_basis": basis_mode,
    }
    if judgment_change is not None:
        details["judgment_change"] = judgment_change
    caveats: list[str] = []
    if classification == "statement_not_found_in_scope":
        caveats.append("NOT_FOUND is limited to the stated observation scope and authorised materials; it does not prove the proposition never occurred.")
    elif classification == "statement_found_in_scope":
        caveats.append("FOUND is limited to the stated observation scope and authorised materials; it is not a finding about intent or other periods.")
    elif classification == "procedural_default_pass":
        caveats.append("DEFAULT_PASS is a procedural no-objection outcome (investigated=False), never an investigation finding.")
    elif classification == "service_non_completion":
        caveats.append("A missing report or incomplete procedure is recorded as non-completion only; it is not a finding that the subject breached anything.")
    elif classification == "statement_insufficient_material":
        caveats.append("INSUFFICIENT_MATERIAL is neither a finding of breach nor of compliance.")
    elif classification == "statement_inconclusive":
        caveats.append("INCONCLUSIVE is not a finding of breach or compliance.")
    elif is_correction:
        caveats.append("A correction appends a new version; it does not by itself determine fault, intent or who was mistaken.")
    if validity == "WITHDRAWN":
        caveats.append("The statement was withdrawn by its issuer; the old version remains on record and no ledger transfer is reversed by the withdrawal.")

    return {
        "record_id": f"claim:{claim_id}",
        "record_type": record_type,
        "category": category,
        "classification": classification,
        "occurred_at": issued_at,
        "visibility": record_visibility,
        "subject_role": subject_role,
        "summary": _claim_short_summary(claim, as_of_iso=as_of_iso),
        "details": details,
        "sources": [
            {"kind": "attestation_claims", "id": claim_id},
            {"kind": "attestation_cases", "id": details["case_id"]},
        ],
        "caveats": caveats,
    }


def build_withdrawal_record(
    claim: Mapping[str, Any],
    *,
    record_visibility: str,
    subject_role: str,
) -> dict[str, Any] | None:
    withdrawn_at = iso(claim.get("withdrawn_at"))
    if not withdrawn_at:
        return None
    claim_id = str(claim.get("claim_id") or "")
    return {
        "record_id": f"withdrawal:{claim_id}",
        "record_type": "statement_withdrawal",
        "category": "judgment_corrections",
        "classification": "withdrawal",
        "occurred_at": withdrawn_at,
        "visibility": record_visibility,
        "subject_role": subject_role,
        "summary": (
            f"Statement {claim_id} was withdrawn by the issuing service at {withdrawn_at}. "
            "The previous statement row and any old ledger transfers remain; withdrawal is recorded as a fact, not a finding of fault."
        ),
        "details": {
            "claim_id": claim_id,
            "case_id": str(claim.get("case_id") or ""),
            "root_claim_id": str(claim.get("root_claim_id") or ""),
            "withdrawn_at": withdrawn_at,
            "previous_conclusion": claim.get("conclusion"),
            "recorded_reason": None,
            "old_ledger_transfers_reversed": False,
        },
        "sources": [{"kind": "attestation_claims", "id": claim_id}],
        "caveats": [
            "Withdrawal is append-only and leaves old statements visible to earlier as_of views; it does not reverse past payments.",
            "The motive for a withdrawal is not inferred.",
        ],
    }


# ---------------------------------------------------------------------------
# Case
# ---------------------------------------------------------------------------


def _as_of_in(value: Any, as_of_dt: datetime) -> bool:
    dt = parse_iso(value)
    return bool(dt is not None and dt <= as_of_dt)


def _pending_challenge(challenge: Mapping[str, Any], as_of_dt: datetime) -> bool:
    if not _as_of_in(challenge.get("submitted_at"), as_of_dt):
        return False
    ruled = parse_iso(challenge.get("ruled_at"))
    return ruled is None or ruled > as_of_dt


def derive_case_status(case: Mapping[str, Any], *, claims: Sequence[Mapping[str, Any]], challenges: Sequence[Mapping[str, Any]], as_of_dt: datetime) -> str:
    if _as_of_in(case.get("closed_at"), as_of_dt):
        return "CLOSED"
    if any(_pending_challenge(c, as_of_dt) for c in challenges if isinstance(c, Mapping)):
        return "CHALLENGED"
    if claims:
        return "ISSUED"
    if _as_of_in(case.get("triggered_at"), as_of_dt):
        return "UNDER_REVIEW"
    if _as_of_in(case.get("material_requested_at"), as_of_dt):
        return "AWAITING_MATERIAL"
    return "OPEN"


def _is_not_yet_due(case: Mapping[str, Any], *, claims: Sequence[Mapping[str, Any]], as_of_dt: datetime) -> bool:
    if claims:
        return False
    mode = str(case.get("mode") or "").upper()
    start = parse_iso(case.get("observation_start"))
    end = parse_iso(case.get("observation_end"))
    if start is None or end is None:
        return False
    if mode == "PERIODIC":
        interval = int(case.get("report_interval_seconds") or 0)
        from datetime import timedelta

        first = min(start + timedelta(seconds=float(interval)), end) if interval > 0 else end
        return as_of_dt < first
    if mode == "EXCEPTION":
        triggered = parse_iso(case.get("triggered_at"))
        if triggered is not None and triggered <= as_of_dt:
            return False
        return as_of_dt < end
    return as_of_dt < end


def _outcome_quality(claims: Sequence[Mapping[str, Any]]) -> str:
    if not claims:
        return "no_statement_recorded"
    conclusions = {str(c.get("conclusion") or "").upper() for c in claims}
    investigated = any(bool(c.get("investigated")) for c in claims)
    if conclusions & _SUBSTANTIVE_CONCLUSIONS and investigated:
        return "substantive"
    if "INCONCLUSIVE" in conclusions:
        return "inconclusive"
    if conclusions and conclusions.issubset(_NON_COMPLETION_CONCLUSIONS):
        return "non_completion"
    if conclusions & _PROCEDURAL_CONCLUSIONS:
        return "procedural"
    return "recorded_other"


def _fee_status_as_of(payments: Sequence[Mapping[str, Any]]) -> str:
    kinds = {str(p.get("kind") or "").upper() for p in payments}
    if "FEE_REFUND" in kinds:
        return "REFUNDED"
    if "FEE_RELEASE" in kinds:
        return "RELEASED"
    if "FEE_ESCROW" in kinds:
        return "ESCROWED"
    return "NONE"


def build_case_record(
    case: Mapping[str, Any],
    *,
    claims: Sequence[Mapping[str, Any]],
    challenges: Sequence[Mapping[str, Any]],
    payments: Sequence[Mapping[str, Any]],
    reservation_state: Mapping[str, Any] | None,
    as_of_dt: datetime,
    as_of_iso: str,
    record_visibility: str,
    subject_role: str,
    guarantee_visible: bool,
) -> dict[str, Any]:
    case_id = str(case.get("case_id") or "")
    status_as_of = derive_case_status(case, claims=claims, challenges=challenges, as_of_dt=as_of_dt)
    not_yet_due = _is_not_yet_due(case, claims=claims, as_of_dt=as_of_dt)
    quality = _outcome_quality(claims)
    if not claims:
        if status_as_of == "CLOSED":
            classification = "closed_without_statement"
        elif not_yet_due:
            classification = "not_yet_due_certification"
        else:
            classification = "in_progress_certification"
    elif status_as_of == "CHALLENGED":
        classification = "challenged_certification"
    else:
        classification = "completed_certification"

    open_at = iso(case.get("opened_at")) or iso(case.get("created_at"))
    obs_end = parse_iso(case.get("observation_end"))
    challenge_deadline = iso(case.get("challenge_deadline"))
    close_at = iso(case.get("close_at"))
    next_due = iso(case.get("next_report_due_at"))
    pending_notes: list[str] = []
    if classification == "not_yet_due_certification" and obs_end is not None:
        pending_notes.append(f"observation window ends at {obs_end.isoformat()}; no outcome is due yet")
    if str(case.get("mode") or "").upper() == "NO_OBJECTION" and challenge_deadline and as_of_dt < parse_iso(challenge_deadline):
        pending_notes.append(f"no-objection challenge deadline is {challenge_deadline}")
    total_periods = int(case.get("periods_total") or 0)
    reported = sum(1 for c in claims if str(c.get("statement_kind") or "").upper() == "PERIOD_REPORT")
    missing = sum(1 for c in claims if str(c.get("statement_kind") or "").upper() == "MISSING_REPORT")
    if total_periods > reported + missing:
        pending_notes.append(f"{total_periods - reported - missing} periodic report period(s) not yet recorded at this cutoff")
    if next_due and as_of_dt < parse_iso(next_due):
        pending_notes.append(f"next report is due at {next_due}")
    open_challenge_windows = [
        iso(c.get("challengeable_until"))
        for c in claims
        if c.get("challengeable_until") and as_of_dt < parse_iso(c.get("challengeable_until"))
    ]
    if open_challenge_windows and status_as_of != "CHALLENGED":
        pending_notes.append(f"a statement challenge window remains open until {min(open_challenge_windows)}")
    pending_challenges = sum(1 for c in challenges if _pending_challenge(c, as_of_dt))
    if pending_challenges:
        pending_notes.append(f"{pending_challenges} challenge(s) pending at this cutoff; no ruling is visible yet")
    if status_as_of != "CLOSED" and close_at and as_of_dt < parse_iso(close_at):
        pending_notes.append(f"case closes no earlier than {close_at} unless closed earlier")

    details: dict[str, Any] = {
        "case_id": case_id,
        "service_id": str(case.get("service_id") or ""),
        "client_id": str(case.get("client_id") or ""),
        "subject_id": str(case.get("subject_id") or ""),
        "mode": str(case.get("mode") or ""),
        "status_as_of": status_as_of,
        "status_derivation": "timestamped evidence at as_of (claims/challenges/closed_at/triggered_at), not the current row status",
        "observation_start": case.get("observation_start"),
        "observation_end": case.get("observation_end"),
        "opened_at": open_at,
        "issued_at_as_of": iso(case.get("issued_at")) if _as_of_in(case.get("issued_at"), as_of_dt) else None,
        "challenged_at_as_of": iso(case.get("challenged_at")) if _as_of_in(case.get("challenged_at"), as_of_dt) else None,
        "closed_at_as_of": iso(case.get("closed_at")) if _as_of_in(case.get("closed_at"), as_of_dt) else None,
        "periods_total": total_periods,
        "periods_reported_as_of": reported,
        "periods_missing_as_of": missing,
        "challenge_window_seconds": int(case.get("challenge_window_seconds") or 0),
        "challenge_deadline": challenge_deadline,
        "next_report_due_at": next_due,
        "close_at": close_at,
        "fee": float(case.get("fee") or 0.0),
        "fee_status_as_of": _fee_status_as_of(payments),
        "outcome_quality": quality,
        "claim_ids_as_of": [str(c.get("claim_id")) for c in claims],
        "challenge_ids_as_of": [str(c.get("challenge_id")) for c in challenges if _as_of_in(c.get("submitted_at"), as_of_dt)],
        "pending_notes": pending_notes,
        "pending_or_not_yet_due": bool(not_yet_due or status_as_of in {"OPEN", "UNDER_REVIEW", "AWAITING_MATERIAL", "CHALLENGED"}),
    }
    if guarantee_visible:
        state = dict(reservation_state) if isinstance(reservation_state, Mapping) else {
            "status_as_of": "not_recorded",
            "reserved_as_of": None,
            "note": "No bond reservation row was recorded/readable for this case; guarantee figures are not assumed.",
        }
        details["case_guarantee"] = {
            "guarantee_limit": float(case.get("guarantee_limit") or 0.0),
            "obligor_service_id": str(case.get("service_id") or ""),
            "obligee_role": "client/beneficiary" if subject_role in {"client", "subject"} else "other_party",
            "reservation": state,
            "shared_bond_account_disclosure": "operator_only" if False else "see guarantees.shared_bond_account",
            "note": "Nominal guarantee limit for this case only; it is not the subject's total exposure. All case reservations share the service's bond account.",
        }
        if pending_notes:
            details["pending_notes"] = pending_notes

    if classification == "completed_certification" and quality == "non_completion":
        summary = f"Certification case {case_id} ({case.get('mode')}): closed/reported only with non-completion records; no substantive finding recorded."
    elif classification == "completed_certification":
        summary = f"Certification case {case_id} ({case.get('mode')}): reached a recorded outcome at this cutoff; outcome quality={quality}."
    elif classification == "challenged_certification":
        summary = f"Certification case {case_id} ({case.get('mode')}): statements issued and a challenge is pending at this cutoff."
    elif classification == "not_yet_due_certification":
        summary = f"Certification case {case_id} ({case.get('mode')}): started but its outcome is not yet due at this cutoff; no finding is implied."
    elif classification == "closed_without_statement":
        summary = f"Certification case {case_id} ({case.get('mode')}): closed without a recorded statement; no finding is implied."
    else:
        summary = f"Certification case {case_id} ({case.get('mode')}): in progress at this cutoff; no outcome recorded yet."

    caveats = [
        "Case phase/status is replayed from timestamped evidence at as_of; a later closure or ruling is not visible in an earlier view.",
    ]
    if quality == "non_completion" or classification == "not_yet_due_certification":
        caveats.append("An unfinished or non-completion state is not an adverse finding about the subject.")
    return {
        "record_id": f"case:{case_id}",
        "record_type": "certification_case",
        "category": "certification_cases",
        "classification": classification,
        "occurred_at": open_at,
        "visibility": record_visibility,
        "subject_role": subject_role,
        "summary": summary,
        "details": details,
        "sources": [{"kind": "attestation_cases", "id": case_id}],
        "caveats": caveats,
    }


# ---------------------------------------------------------------------------
# Challenges
# ---------------------------------------------------------------------------


def challenge_classification(challenge: Mapping[str, Any], *, as_of_dt: datetime) -> str:
    ruled = parse_iso(challenge.get("ruled_at"))
    if ruled is None or ruled > as_of_dt:
        return "challenge_pending"
    ruling = str(challenge.get("ruling") or challenge.get("status") or "").upper()
    return {
        "UPHELD": "challenge_upheld",
        "OVERTURNED": "challenge_overturned",
        "INSUFFICIENT_MATERIAL": "challenge_insufficient_material",
        "LATE": "challenge_late",
        "NO_REVIEW": "challenge_no_review",
    }.get(ruling, "challenge_pending")


def build_challenge_record(
    challenge: Mapping[str, Any],
    *,
    as_of_dt: datetime,
    record_visibility: str,
    subject_role: str,
) -> dict[str, Any]:
    cid = str(challenge.get("challenge_id") or "")
    classification = challenge_classification(challenge, as_of_dt=as_of_dt)
    ruled_at = parse_iso(challenge.get("ruled_at"))
    ruled_visible = ruled_at is not None and ruled_at <= as_of_dt
    ruling = str(challenge.get("ruling") or challenge.get("status") or "").upper() if ruled_visible else None
    status_as_of = ruling if ruled_visible else "PENDING"
    appeal_deadline = iso(challenge.get("appeal_deadline"))
    final_raw = bool(challenge.get("final"))
    if not ruled_visible:
        final_as_of = False
    elif appeal_deadline and as_of_dt < parse_iso(appeal_deadline):
        final_as_of = False
    else:
        final_as_of = final_raw or not appeal_deadline
    detail = challenge.get("ruling_detail") if isinstance(challenge.get("ruling_detail"), Mapping) else {}
    safe_detail_keys = (
        "finance_settled",
        "finance_outcome",
        "deposit_status",
        "guarantee_consumed",
        "review_fee",
        "payout_amount",
        "client_share",
        "forfeit_to_service",
        "ruling",
        "conclusion",
        "new_claim_id",
        "reason",
        "appeal_deadline",
    )
    safe_detail = {key: detail[key] for key in safe_detail_keys if key in detail and detail[key] is not None}

    if classification == "challenge_pending":
        summary = f"Challenge {cid} against claim {challenge.get('claim_id')} is pending at this cutoff; no ruling is visible yet."
    elif classification == "challenge_overturned":
        summary = (
            f"Challenge {cid} was OVERTURNED by independent review at {iso(challenge.get('ruled_at'))}: a new statement changed the prior conclusion. "
            "This records a conclusion change, not who was at fault or whether intent existed."
        )
    elif classification == "challenge_upheld":
        summary = (
            f"Challenge {cid} was UPHELD at {iso(challenge.get('ruled_at'))}: the challenged conclusion stood. "
            "A dismissed challenge is not a finding that the challenger acted in bad faith."
        )
    elif classification == "challenge_insufficient_material":
        summary = (
            f"Challenge {cid} ended INSUFFICIENT_MATERIAL at {iso(challenge.get('ruled_at'))}: the reviewer could not determine the proposition; "
            "it is not an automatic penalty or a finding for either side."
        )
    elif classification == "challenge_late":
        summary = (
            f"Challenge {cid} was recorded LATE at {iso(challenge.get('ruled_at'))}: no review ran, no deposit was charged and the original statement stood."
        )
    elif classification == "challenge_no_review":
        summary = (
            f"Challenge {cid} was recorded NO_REVIEW at {iso(challenge.get('ruled_at'))}: independent review was unavailable/final; "
            "the original statement was not replaced and no adverse inference is drawn."
        )
    else:
        summary = f"Challenge {cid} recorded at this cutoff."

    caveats = [
        "A challenge filing is not itself evidence of wrongdoing by the challenger or the service; only the recorded ruling and money movements are facts.",
    ]
    if classification == "challenge_upheld":
        caveats.append("A dismissed/upheld challenge is not a finding that the challenger acted in bad faith or filed a frivolous claim.")
    if classification == "challenge_overturned":
        caveats.append("An overturned conclusion records a changed statement; error, fault and intent are not determined by this read model.")
    if classification == "challenge_insufficient_material":
        caveats.append("INSUFFICIENT_MATERIAL is not an automatic penalty for the challenger and not a finding against the subject.")
    if classification == "challenge_pending":
        caveats.append("Pending challenges are not counted as adverse findings; their outcome is unknown.")

    return {
        "record_id": f"challenge:{cid}",
        "record_type": "challenge_ruling",
        "category": "challenges",
        "classification": classification,
        "occurred_at": iso(challenge.get("ruled_at")) if ruled_visible else iso(challenge.get("submitted_at")),
        "visibility": record_visibility,
        "subject_role": subject_role,
        "summary": summary,
        "details": {
            "challenge_id": cid,
            "case_id": str(challenge.get("case_id") or ""),
            "claim_id": challenge.get("claim_id"),
            "challenger_id": str(challenge.get("challenger_id") or ""),
            "review_level": int(challenge.get("review_level") or 1),
            "status_as_of": status_as_of,
            "ruling_as_of": ruling,
            "final_as_of": bool(final_as_of),
            "deposit_amount": float(challenge.get("deposit_amount") or 0.0),
            "deposit_paid_recorded": bool(challenge.get("deposit_paid")),
            "appeal_deadline_as_of": appeal_deadline if ruled_visible else None,
            "ruling_reason": str(challenge.get("ruling_reason") or "") if ruled_visible else None,
            "grounds": str(challenge.get("grounds") or ""),
            "ruling_detail_as_of": safe_detail if ruled_visible else {},
        },
        "sources": [
            {"kind": "attestation_challenges", "id": cid},
            {"kind": "attestation_cases", "id": str(challenge.get("case_id") or "")},
        ],
        "caveats": caveats,
    }


__all__ = [
    "SCHEMA",
    "parse_iso",
    "iso",
    "identity_variants",
    "variants_for",
    "normalize_identity",
    "statement_classification",
    "build_statement_record",
    "build_withdrawal_record",
    "derive_case_status",
    "build_case_record",
    "challenge_classification",
    "build_challenge_record",
]
