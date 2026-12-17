"""Payment/company/lifecycle record builders plus coverage and summary helpers.

Part of the P5 credit-history read model.  Pure functions over already-built
records; no database access, no writes, no scoring/ranking/probability.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from ifrontier.services.credit_history_views import iso, parse_iso

SCHEMA = "credit_history.v1"

CATEGORY_ORDER = (
    "certification_cases",
    "statements",
    "judgment_corrections",
    "challenges",
    "service_completion",
    "service_lifecycle",
    "contracts",
    "guarantees",
    "payments",
    "company_disclosures",
)

KIND_ALIASES = {
    "FEE_ESCROW": "fee_escrow",
    "FEE_RELEASE": "fee_release",
    "FEE_REFUND": "fee_refund",
    "CHALLENGE_DEPOSIT": "challenge_deposit",
    "DEPOSIT_REFUND": "deposit_refund",
    "DEPOSIT_FORFEIT": "deposit_forfeit",
    "REVIEW_FEE": "review_fee",
    "GUARANTEE_PAYOUT": "guarantee_payout",
    "CLIENT_SHARE": "client_share_payout",
}

READING_CAVEATS = (
    "This view is a record list, not a credit score, ranking, good/bad label or default probability; consumers judge from the listed facts and the stated coverage.",
    "Absence of visible adverse records is not evidence of no risk, and a limited-scope NOT_FOUND / DEFAULT_PASS is not proof that the proposition did not occur.",
    "Motive and intent (including intentional deception) are not inferred; only recorded statements, rulings, corrections, contract execution and payments are shown.",
    "Pending/not-yet-due items and unverified/incomplete items are kept separate from completed outcomes; they are not counted as adverse findings or as clean results.",
    "Registered guarantee/liability amounts are nominal commitments for recorded cases, not the subject's total economic exposure; free-form DSL contracts and off-registry obligations remain unknown.",
)

PUBLIC_CAVEATS = (
    "PUBLIC scope includes only publicly disclosed statements, approved company disclosures and public service registration facts; it never reveals whether additional non-public records exist.",
    "A public statement is shown only after its disclosed_at time; corrections and withdrawals are visible only from their own record time.",
)


# ---------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------


def payment_classification(payment: Mapping[str, Any]) -> str:
    kind = str(payment.get("kind") or "").upper()
    return KIND_ALIASES.get(kind, "payment_other")


def build_payment_record(
    payment: Mapping[str, Any],
    *,
    record_visibility: str,
    subject_role: str,
    subject_accounts: Iterable[str],
    bond_accounts: Iterable[str],
    ledger_entries: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    pid = str(payment.get("payment_id") or "")
    kind = str(payment.get("kind") or "")
    classification = payment_classification(payment)
    from_acc = str(payment.get("from_account") or "").strip().lower()
    to_acc = str(payment.get("to_account") or "").strip().lower()
    mine = {str(a).strip().lower() for a in subject_accounts if str(a or "").strip()}
    bonds = {str(a).strip().lower() for a in bond_accounts if str(a or "").strip()}
    if from_acc in mine and to_acc in mine:
        direction = "internal_between_subject_accounts"
    elif from_acc in mine:
        direction = "outflow_from_subject"
    elif to_acc in mine:
        direction = "inflow_to_subject"
    else:
        direction = "not_a_subject_account"
    entries = [e for e in ledger_entries if str(e.get("event_id") or "") == str(payment.get("event_id") or "")]
    confirmed = bool(entries)
    amount = float(payment.get("amount") or 0.0)
    guarantee_related = classification in {"guarantee_payout", "client_share_payout"}
    bond_related = from_acc in bonds or to_acc in bonds
    details: dict[str, Any] = {
        "payment_id": pid,
        "case_id": payment.get("case_id"),
        "challenge_id": payment.get("challenge_id"),
        "kind": kind,
        "from_account": from_acc,
        "to_account": to_acc,
        "amount": amount,
        "status": str(payment.get("status") or ""),
        "created_at": iso(payment.get("created_at")),
        "note": str(payment.get("note") or ""),
        "subject_direction": direction,
        "guarantee_related": guarantee_related,
        "bond_related": bond_related,
        "ledger_event_id": str(payment.get("event_id") or ""),
        "ledger_entry_count": len(entries),
        "ledger_confirmed": confirmed,
    }
    caveats: list[str] = []
    if not confirmed:
        caveats.append(
            "The payment row has no matching ledger entries in this room at read time; do not treat it as a confirmed movement without checking the ledger."
        )
    else:
        caveats.append("Confirmed against linked ledger entries; amounts are actual recorded flows, not self-reported totals.")
    if not entries:
        evidence_state = "unconfirmed_no_matching_ledger_entry"
    else:
        evidence_state = "ledger_entries_present"
    summary = (
        f"Payment {pid} ({kind}): {amount} from {from_acc} to {to_acc} at {iso(payment.get('created_at'))}; "
        f"subject direction={direction}; ledger_confirmed={confirmed}."
    )
    return {
        "record_id": f"payment:{pid}",
        "record_type": "payment_flow",
        "category": "payments",
        "classification": classification,
        "occurred_at": iso(payment.get("created_at")),
        "visibility": record_visibility,
        "subject_role": subject_role,
        "summary": summary,
        "details": {**details, "evidence_state": evidence_state},
        "sources": [
            {"kind": "attestation_payments", "id": pid},
            *[{"kind": "ledger_entries", "id": str(e.get("entry_id"))} for e in entries],
        ],
        "caveats": caveats,
    }


# ---------------------------------------------------------------------------
# Company disclosure / service lifecycle
# ---------------------------------------------------------------------------


def build_company_disclosure_record(disclosure: Mapping[str, Any], *, record_visibility: str, subject_role: str) -> dict[str, Any]:
    did = str(disclosure.get("disclosure_id") or "")
    disclosed = iso(disclosure.get("disclosed_at"))
    return {
        "record_id": f"company_disclosure:{did}",
        "record_type": "company_disclosure",
        "category": "company_disclosures",
        "classification": "public_company_disclosure",
        "occurred_at": disclosed,
        "visibility": record_visibility,
        "subject_role": subject_role,
        "summary": (
            f"Approved public company disclosure {did}: symbol={disclosure.get('symbol')} state={disclosure.get('state')} "
            f"occurred_at={disclosure.get('occurred_at')} disclosed_at={disclosed}."
        ),
        "details": {
            "disclosure_id": did,
            "symbol": disclosure.get("symbol"),
            "state": disclosure.get("state"),
            "reason": disclosure.get("reason"),
            "occurred_at": iso(disclosure.get("occurred_at")),
            "disclosed_at": disclosed,
            "projection": "approved_public_only",
        },
        "sources": [{"kind": "company_disclosures", "id": did}],
        "caveats": [
            "Only an approved public projection is included; internal company facts/evidence, unapproved facts and private collector times are not shown.",
            "Approved disclosure is not a news/WS broadcast record; publication to feeds is a separate layer.",
        ],
    }


def build_service_lifecycle_record(event: Mapping[str, Any], *, record_visibility: str, subject_role: str) -> dict[str, Any] | None:
    ltype = str(event.get("logical_type") or "").lower()
    classification = {
        "attestation.service_exiting": "service_exiting",
        "attestation.service_exited": "service_exit",
        "attestation.service_reactivated": "service_reactivated",
    }.get(ltype)
    if classification is None:
        return None
    payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
    sid = str(payload.get("service_id") or "")
    occurred = iso(event.get("occurred_at"))
    if classification == "service_exiting":
        summary = f"Service {sid} entered EXITING at {occurred}: it stops accepting new orders while existing cases continue; this is not a finding about service quality."
    elif classification == "service_exit":
        summary = f"Service {sid} was TERMINATED at {occurred}: open cases follow the accepted failure policy; exit alone is not an adverse judgment."
    else:
        summary = f"Service {sid} was reactivated at {occurred}; prior history is retained and not erased."
    return {
        "record_id": f"service_event:{event.get('event_id')}",
        "record_type": "service_lifecycle",
        "category": "service_lifecycle",
        "classification": classification,
        "occurred_at": occurred,
        "visibility": record_visibility,
        "subject_role": subject_role,
        "summary": summary,
        "details": {
            "service_id": sid,
            "event_type": ltype,
            "occurred_at": occurred,
            "event_id": str(event.get("event_id") or ""),
            "operator_note": None,
        },
        "sources": [{"kind": "events", "id": str(event.get("event_id") or "")}],
        "caveats": ["Service lifecycle events are facts about the service identity; exit does not by itself establish a breach or intent."],
    }


# ---------------------------------------------------------------------------
# Ordering, summary, coverage
# ---------------------------------------------------------------------------


def sort_records(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    def key(item: Mapping[str, Any]) -> tuple[Any, ...]:
        dt = parse_iso(item.get("occurred_at"))
        category = str(item.get("category") or "")
        try:
            rank = CATEGORY_ORDER.index(category)
        except ValueError:
            rank = len(CATEGORY_ORDER)
        return (dt or datetime.max.replace(tzinfo=timezone.utc), rank, str(item.get("record_id") or ""))

    return [dict(item) for item in sorted(records, key=key)]


def summarize_records(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    by_category: dict[str, int] = {}
    by_classification: dict[str, int] = {}
    statements: dict[str, int] = {}
    challenge_rulings: dict[str, int] = {}
    contract_status: dict[str, int] = {}
    cause_counts: dict[str, int] = {}
    payment_kinds: dict[str, int] = {}
    for record in records:
        category = str(record.get("category") or "")
        classification = str(record.get("classification") or "")
        by_category[category] = by_category.get(category, 0) + 1
        by_classification[classification] = by_classification.get(classification, 0) + 1
        details = record.get("details") if isinstance(record.get("details"), Mapping) else {}
        if record.get("record_type") in {"statement", "correction_statement"}:
            conclusion = str(details.get("conclusion") or "UNKNOWN")
            statements[conclusion] = statements.get(conclusion, 0) + 1
        if record.get("record_type") == "challenge_ruling":
            ruling = str(details.get("ruling_as_of") or "PENDING")
            challenge_rulings[ruling] = challenge_rulings.get(ruling, 0) + 1
        if record.get("record_type") == "contract_performance":
            status = str(details.get("status_as_of") or "UNKNOWN")
            contract_status[status] = contract_status.get(status, 0) + 1
            cause = details.get("cause") if isinstance(details.get("cause"), Mapping) else {}
            cause_cls = str(cause.get("classification") or "")
            if cause_cls:
                cause_counts[cause_cls] = cause_counts.get(cause_cls, 0) + 1
        if record.get("record_type") == "payment_flow":
            kind = str(details.get("kind") or "UNKNOWN")
            payment_kinds[kind] = payment_kinds.get(kind, 0) + 1
    return {
        "visible_records": len(records),
        "by_category": dict(sorted(by_category.items())),
        "by_classification": dict(sorted(by_classification.items())),
        "attestation": {
            "completed_cases": sum(
                1 for r in records if r.get("category") == "certification_cases" and r.get("classification") == "completed_certification"
            ),
            "challenged_cases": by_classification.get("challenged_certification", 0),
            "in_progress_cases": by_classification.get("in_progress_certification", 0),
            "not_yet_due_cases": by_classification.get("not_yet_due_certification", 0),
            "closed_without_statement_cases": by_classification.get("closed_without_statement", 0),
            "statements_by_conclusion": dict(sorted(statements.items())),
            "challenges_by_ruling": dict(sorted(challenge_rulings.items())),
            "voluntary_corrections": by_classification.get("voluntary_correction", 0),
            "judgment_overturned_by_review": by_classification.get("judgment_overturned_by_review", 0),
            "withdrawals": by_classification.get("withdrawal", 0),
            "service_non_completion": by_classification.get("service_non_completion", 0),
        },
        "contracts": {
            "status_as_of": dict(sorted(contract_status.items())),
            "commitments_performed": by_classification.get("commitment_performed", 0),
            "commitments_not_honored": by_classification.get("commitment_not_honored", 0),
            "commitments_pending": by_classification.get("commitment_pending", 0),
            "cause_classification": dict(sorted(cause_counts.items())),
        },
        "payments": {"by_kind": dict(sorted(payment_kinds.items()))},
    }


def coverage_counts(records: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    pending = 0
    unverified = 0
    cause_not_disclosed = 0
    cause_unknown = 0
    for record in records:
        classification = str(record.get("classification") or "")
        details = record.get("details") if isinstance(record.get("details"), Mapping) else {}
        if classification in {
            "challenge_pending",
            "not_yet_due_certification",
            "in_progress_certification",
            "challenged_certification",
            "commitment_pending",
        }:
            pending += 1
        if classification in {
            "statement_inconclusive",
            "statement_insufficient_material",
            "statement_not_found_in_scope",
            "procedural_default_pass",
            "service_non_completion",
            "challenge_insufficient_material",
            "challenge_late",
            "challenge_no_review",
        }:
            unverified += 1
        if record.get("record_type") == "contract_performance":
            cause = details.get("cause") if isinstance(details.get("cause"), Mapping) else {}
            cc = str(cause.get("classification") or "")
            if cc in {"cause_not_disclosed", "partially_disclosed"}:
                cause_not_disclosed += 1
            if cc in {"cause_not_recorded_or_unknown", "not_applicable"} and classification == "commitment_not_honored":
                cause_unknown += 1
    return {
        "pending_or_not_yet_due_count": pending,
        "unverified_or_procedural_count": unverified,
        "cause_not_disclosed_count": cause_not_disclosed,
        "cause_unknown_count": cause_unknown,
    }


def build_unknowns(records: Sequence[Mapping[str, Any]], *, public_only: bool, has_contracts: bool) -> list[dict[str, Any]]:
    counts = coverage_counts(records)
    unknown_items: list[dict[str, Any]] = [
        {
            "id": "intent_or_motive",
            "status": "not_determined",
            "note": "Intentional deception/fraud and other motives are not inferred; only recorded statements, rulings, corrections, execution results and payments are shown.",
        },
        {
            "id": "total_exposure",
            "status": "unknown",
            "note": "Registered guarantee/liability amounts cover only recorded attestation cases; free-form DSL contracts, off-registry promises and future obligations may add exposure not shown here.",
        },
        {
            "id": "free_dsl_economic_substance",
            "status": "unknown",
            "note": (
                "Free-form contract terms are not classified into economic exposure or guarantee equivalence; "
                + ("contracts are not visible in this scope." if public_only else "visible contracts are listed by recorded execution, not by inferred economic substance.")
            ),
            "visible_contracts_considered": 0 if public_only else sum(1 for r in records if r.get("category") == "contracts"),
        },
        {
            "id": "not_authorized_record_count",
            "status": "unknown",
            "note": "This view never reveals whether additional non-public or out-of-scope records exist.",
        },
        {
            "id": "pending_or_not_yet_due",
            "status": "counted" if counts["pending_or_not_yet_due_count"] else "none_visible",
            "note": "Pending/not-yet-due records are listed separately and are not treated as adverse or clean outcomes.",
        },
    ]
    if public_only:
        unknown_items.append(
            {
                "id": "non_public_records",
                "status": "not_visible",
                "note": "Public scope cannot include non-public cases, private statements, contracts, payments or unapproved company facts; their existence/count is not disclosed.",
            }
        )
    return unknown_items


def build_caveats(*, public_only: bool, subject_kind: str) -> list[str]:
    out = list(READING_CAVEATS)
    if public_only:
        out.extend(PUBLIC_CAVEATS)
    else:
        out.append("This observer-entitled view still covers only records the observer may read; other records and off-registry facts remain outside coverage.")
    if subject_kind == "company":
        out.append("Company records here are approved public disclosures only; internal facts, evidence receipts and unapproved drafts are not included.")
    return out


__all__ = [
    "SCHEMA",
    "CATEGORY_ORDER",
    "READING_CAVEATS",
    "PUBLIC_CAVEATS",
    "payment_classification",
    "build_payment_record",
    "build_company_disclosure_record",
    "build_service_lifecycle_record",
    "sort_records",
    "summarize_records",
    "coverage_counts",
    "build_unknowns",
    "build_caveats",
]
