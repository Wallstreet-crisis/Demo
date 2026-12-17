"""Observer-scoped read policy for attestation cases, materials and statements."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from ifrontier.services.attestation_registry_common import (
    CLAIM_ACTIVE,
    CLAIM_EXPIRED,
    CLAIM_SUPERSEDED,
    CLAIM_WITHDRAWN,
    MATERIAL_CASE_PARTIES,
    MATERIAL_PRIVATE,
    MATERIAL_REVIEWER_ONLY,
    MATERIAL_SERVICE_ONLY,
    _load_case,
    _load_service,
    _now,
    _parse_dt,
    identity_variants,
)


def case_reader_ids(
    case: Mapping[str, Any],
    *,
    service: Mapping[str, Any] | None = None,
    reviewer: Mapping[str, Any] | None = None,
) -> set[str]:
    """Identities allowed to read a case and its non-public statements.

    Readers are the client, the subject, the issuing service (identity and
    operator/controller), the independent reviewer (identity and controller),
    and explicitly authorised readers recorded in the accepted terms.  Material
    working papers are further restricted by each material's own visibility.
    """
    values: list[Any] = [
        case.get("client_id"),
        case.get("subject_id"),
        case.get("service_id"),
        case.get("reviewer_service_id"),
    ]
    terms = case.get("terms") if isinstance(case.get("terms"), Mapping) else {}
    policy = case.get("policy") if isinstance(case.get("policy"), Mapping) else {}
    values.extend(terms.get("authorized_readers") or [])
    values.extend(policy.get("authorized_readers") or [])
    if service:
        values.extend([service.get("service_id"), service.get("controller_id")])
    if reviewer:
        values.extend([reviewer.get("service_id"), reviewer.get("controller_id")])
    out: set[str] = set()
    for value in values:
        out.update(identity_variants(value))
    return out


def _case_is_readable(
    observer: object,
    case: Mapping[str, Any],
    *,
    service: Mapping[str, Any] | None = None,
    reviewer: Mapping[str, Any] | None = None,
) -> bool:
    if observer is None:
        return True
    return bool(identity_variants(observer) & case_reader_ids(case, service=service, reviewer=reviewer))


def _material_readers(
    material: Mapping[str, Any],
    case: Mapping[str, Any],
    *,
    service: Mapping[str, Any] | None = None,
    reviewer: Mapping[str, Any] | None = None,
) -> set[str]:
    allowed = set(identity_variants(material.get("submitted_by")))
    for value in material.get("authorized_readers") or []:
        allowed.update(identity_variants(value))
    visibility = str(material.get("visibility") or MATERIAL_CASE_PARTIES).upper()
    if visibility == MATERIAL_PRIVATE:
        return allowed
    if visibility == MATERIAL_SERVICE_ONLY:
        if service:
            allowed.update(identity_variants(service.get("service_id")))
            allowed.update(identity_variants(service.get("controller_id")))
        return allowed
    if visibility == MATERIAL_REVIEWER_ONLY:
        if reviewer:
            allowed.update(identity_variants(reviewer.get("service_id")))
            allowed.update(identity_variants(reviewer.get("controller_id")))
        return allowed
    if visibility == MATERIAL_CASE_PARTIES:
        allowed.update(case_reader_ids(case, service=service, reviewer=reviewer))
        return allowed
    # Unknown visibility: fail closed.
    return allowed


def material_readable_by(
    observer: object,
    material: Mapping[str, Any],
    case: Mapping[str, Any],
    *,
    service: Mapping[str, Any] | None = None,
    reviewer: Mapping[str, Any] | None = None,
    as_of: object | None = None,
) -> bool:
    """Whether ``observer`` may read this material at ``as_of``."""
    if observer is None:
        return True
    if not identity_variants(observer):
        return False
    if as_of is not None:
        when = as_of if isinstance(as_of, datetime) else _parse_dt(as_of, name="as_of")
        if _parse_dt(material.get("submitted_at"), name="submitted_at") > when:
            return False
    return bool(identity_variants(observer) & _material_readers(material, case, service=service, reviewer=reviewer))


def _claim_as_of_dt(claim: Mapping[str, Any], as_of: object | None = None) -> datetime:
    return _parse_dt(as_of, name="as_of") if as_of is not None else _now()


def claim_as_of_status(claim: Mapping[str, Any], as_of: object | None = None) -> str:
    """Derive a claim's validity status as seen from ``as_of``.

    Returns ``NOT_YET_ISSUED`` before ``issued_at``.  ``SUPERSEDED`` and
    ``WITHDRAWN`` take effect at their recorded timestamps, so an old view
    (``as_of`` before the correction/withdrawal) still sees ``ACTIVE``.
    """
    when = _claim_as_of_dt(claim, as_of)
    if _parse_dt(claim.get("issued_at"), name="issued_at") > when:
        return "NOT_YET_ISSUED"
    changes: list[tuple[datetime, str]] = []
    for field, status in (("superseded_at", CLAIM_SUPERSEDED), ("withdrawn_at", CLAIM_WITHDRAWN)):
        raw = claim.get(field)
        if raw:
            changed_at = _parse_dt(raw, name=field)
            if changed_at <= when:
                changes.append((changed_at, status))
    if changes:
        changes.sort(key=lambda item: item[0])
        return changes[-1][1]
    valid_until = claim.get("valid_until")
    if valid_until and _parse_dt(valid_until, name="valid_until") < when:
        return CLAIM_EXPIRED
    return CLAIM_ACTIVE


def _claim_public_fields(claim: Mapping[str, Any], as_of: object | None = None) -> dict[str, Any]:
    when = _claim_as_of_dt(claim, as_of)
    return {
        "claim_id": claim["claim_id"],
        "case_id": claim["case_id"],
        "root_claim_id": claim["root_claim_id"],
        "issuer_id": claim["issuer_id"],
        "signer_id": claim["signer_id"],
        "statement_kind": claim["statement_kind"],
        "conclusion": claim["conclusion"],
        "version": int(claim.get("version") or 1),
        "supersedes_claim_id": claim.get("supersedes_claim_id"),
        "corrects_claim_id": claim.get("corrects_claim_id"),
        "period_index": claim.get("period_index"),
        "observation_start": claim["observation_start"],
        "observation_end": claim["observation_end"],
        "proposition_id": claim["proposition_id"],
        "proposition_text": claim["proposition_text"],
        "protocol_version": claim["protocol_version"],
        "issued_at": claim["issued_at"],
        "effective_from": claim.get("effective_from") or claim["issued_at"],
        "disclosed_at": claim.get("disclosed_at"),
        "valid_until": claim.get("valid_until"),
        "validity_status": claim_as_of_status(claim, when),
        "superseded_at": claim.get("superseded_at"),
        "superseded_by_claim_id": claim.get("superseded_by_claim_id"),
        "withdrawn_at": claim.get("withdrawn_at"),
        "investigated": bool(claim.get("investigated")),
        "challengeable_until": claim.get("challengeable_until"),
        "public_summary": claim.get("public_summary") or "",
        "basis": claim.get("basis") or {},
    }


def public_claim_view(claim: Mapping[str, Any], as_of: object | None = None) -> dict[str, Any]:
    """Restricted statement view: no working-paper ids, readers or policy."""
    return _claim_public_fields(claim, as_of)


def case_claim_view(claim: Mapping[str, Any], as_of: object | None = None) -> dict[str, Any]:
    """Statement view for case readers: includes working-paper references."""
    view = _claim_public_fields(claim, as_of)
    view["visibility"] = claim.get("visibility")
    view["evidence_refs"] = list(claim.get("evidence_refs") or [])
    view["authorized_readers"] = list(claim.get("authorized_readers") or [])
    view["decision_key"] = claim.get("decision_key")
    return view


def _contract_binding_allows_claim(observer: object, contract_id: object, claim: Mapping[str, Any], as_of: object) -> bool:
    """Lazy bridge so this module never imports the reference module at load time."""
    try:
        from ifrontier.services.attestation_reference import contract_party_may_read_claim
    except Exception:
        return False
    return bool(contract_party_may_read_claim(observer, contract_id, claim, as_of=as_of))


def claim_readable_by(
    observer: object,
    claim: Mapping[str, Any],
    *,
    case: Mapping[str, Any] | None = None,
    service: Mapping[str, Any] | None = None,
    reviewer: Mapping[str, Any] | None = None,
    as_of: object | None = None,
    contract_id: object | None = None,
) -> bool:
    """Whether ``observer`` may read this statement at ``as_of``.

    * public statements become readable at their ``disclosed_at`` (and only
      after ``issued_at``);
    * case readers see the statement (and old versions) after ``issued_at``;
    * a contract party may read a statement referenced by a binding in that
      contract's terms (``contract_id`` provided);
    * before ``issued_at`` nobody may read it; unauthorised/missing callers get
      the generic denial.
    """
    if observer is None:
        return True
    when = _claim_as_of_dt(claim, as_of)
    if _parse_dt(claim.get("issued_at"), name="issued_at") > when:
        return False
    obs_variants = identity_variants(observer)
    if not obs_variants:
        return False
    if str(claim.get("visibility") or "").upper() == "PUBLIC":
        disclosed = claim.get("disclosed_at")
        if disclosed and _parse_dt(disclosed, name="disclosed_at") <= when:
            return True
    if case is None:
        case = _load_case(claim.get("case_id")) or {}
    if service is None:
        service = _load_service(case.get("service_id")) if case else None
    if reviewer is None and case.get("reviewer_service_id"):
        reviewer = _load_service(case.get("reviewer_service_id"))
    if obs_variants & case_reader_ids(case, service=service, reviewer=reviewer):
        return True
    for reader in claim.get("authorized_readers") or []:
        if obs_variants & identity_variants(reader):
            return True
    if contract_id:
        return _contract_binding_allows_claim(observer, contract_id, claim, when)
    return False
