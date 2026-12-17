"""Attestation-statement and world-event plugin facts.

Both fact types are served through lazily imported, separately owned subsystems
(``services.attestation_*`` and ``services.world_facts``) or an explicitly
registered read-only adapter.  Unavailability returns ``RECORD_UNAVAILABLE``
with the plugin point; internal/public projections and version/correction
provenance are preserved without copying evidence/material contents.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from ifrontier.services import evidence_sources as ev
from ifrontier.services.evidence_sources import (
    AdapterNotAvailable,
    FactQueryError,
    Period,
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
    _identity_in,
)

# ---------------------------------------------------------------------------
# Attestation and world-fact plugin adapters
# ---------------------------------------------------------------------------


def _plugin_unavailable(
    fact_type: str, observer: object, target: Mapping[str, Any], period: Period,
    as_of: datetime, info: Mapping[str, Any], *, error: str | None = None,
) -> dict[str, Any]:
    plugin = dict(info)
    if error:
        plugin["error"] = error
    reason = str(info.get("reason") or "adapter_not_available")
    return build_result(
        fact_type=fact_type, observer=observer, target=target, period=period, as_of=as_of,
        status=_UNAVAIL, reason_code=reason,
        detail={"available": False, "plugin": plugin},
        provenance=[],
        coverage=make_coverage(scope="plugin", complete=False, period=period, gaps=[reason]),
        unknowns=["the plugin fact source is not available yet; other fact types still work"],
        summary="The requested plugin fact source is not available; no fact is asserted.",
    )


_SAFE_CLAIM_FIELDS = (
    "claim_id", "case_id", "root_claim_id", "issuer_id", "signer_id", "statement_kind",
    "conclusion", "version", "supersedes_claim_id", "corrects_claim_id", "period_index",
    "observation_start", "observation_end", "proposition_id", "proposition_text",
    "protocol_version", "issued_at", "effective_from", "disclosed_at", "valid_until",
    "validity_status", "superseded_at", "superseded_by_claim_id", "withdrawn_at",
    "visibility", "investigated", "challengeable_until", "public_summary",
)


def _safe_claim(claim: Mapping[str, Any], as_of: datetime | None = None) -> dict[str, Any]:
    out = {k: claim.get(k) for k in _SAFE_CLAIM_FIELDS if k in claim}
    # Evidence/material references are deliberately not copied into fact results.
    # An old as-of view must not see supersession/withdrawal/disclosure metadata
    # that only came into existence after that cutoff.
    validity = str(out.get("validity_status") or "").upper()
    if as_of is not None and validity not in {"SUPERSEDED", "WITHDRAWN"}:
        out["superseded_by_claim_id"] = None
        out["superseded_at"] = None
        out["withdrawn_at"] = None
    if as_of is not None:
        disclosed = ev.parse_iso(out.get("disclosed_at"))
        if disclosed is not None and disclosed > as_of:
            out["disclosed_at"] = None
    return _clean(out)


def verify_statement_issued(
    observer: object, *, principal: str | None = None, claim_id: str | None = None,
    statement_id: str | None = None, case_id: str | None = None,
    via_contract_id: str | None = None, period: Mapping[str, Any] | None = None,
    as_of: Any = None,
) -> dict[str, Any]:
    """Whether a statement/claim was issued by the specified principal.

    Uses the separately owned attestation registry through a lazy adapter; if
    the registry is not installed yet this returns ``RECORD_UNAVAILABLE`` with
    the plugin point, without blocking other fact types.  Unauthorized and
    missing claims are merged into one generic denial.  Only safe claim fields
    are returned (never evidence/material contents or references).
    """
    cid = str(claim_id or statement_id or "").strip() or None
    case = str(case_id or "").strip() or None
    via = str(via_contract_id).strip() if via_contract_id else None
    principal_norm = ev.normalize_identity(principal) if principal else None
    as_of_dt, period_obj = _time_args(period, as_of)
    target = {"principal": principal_norm, "claim_id": cid, "case_id": case, "via_contract_id": via}
    try:
        raw = ev.run_adapter(ev.FACT_STATEMENT_ISSUED, {
            "observer": ev.observer_key(observer), "principal": principal_norm,
            "claim_id": cid, "case_id": case, "via_contract_id": via,
            "as_of": as_of_dt, "period": period_obj, "internal": ev.is_internal_observer(observer),
        })
    except AdapterNotAvailable as exc:
        return _plugin_unavailable(ev.FACT_STATEMENT_ISSUED, observer, target, period_obj, as_of_dt, exc.info)
    if raw.get("not_found") or raw.get("denied"):
        return denied_result(
            fact_type=ev.FACT_STATEMENT_ISSUED, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt,
        )
    claims = [c for c in list(raw.get("claims") or []) if isinstance(c, Mapping)]
    if cid is not None and not claims:
        return denied_result(
            fact_type=ev.FACT_STATEMENT_ISSUED, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt,
        )
    safe_claims = [_safe_claim(c, as_of_dt) for c in claims]
    matched: list[dict[str, Any]] = []
    mismatched_issuer = False
    principal_match_outside = False
    readable_before_cutoff = 0
    for claim, safe in zip(claims, safe_claims):
        issuer = claim.get("issuer_id")
        signer = claim.get("signer_id")
        issued_at = ev.parse_iso(claim.get("issued_at"))
        if issued_at is None or issued_at > as_of_dt:
            continue
        readable_before_cutoff += 1
        if principal_norm is not None and not (_identity_in(principal_norm, [issuer, signer])):
            mismatched_issuer = True
            continue
        if not period_obj.includes(issued_at):
            principal_match_outside = True
            continue
        matched.append({
            "claim": safe,
            "issued_at": issued_at,
            "matched_role": "both" if (principal_norm and _identity_in(principal_norm, [issuer]) and _identity_in(principal_norm, [signer])) else ("issuer_or_signer" if principal_norm else None),
            "raw": claim,
        })
    provenance = []
    for claim, safe in zip(claims, safe_claims):
        issued_at = ev.parse_iso(claim.get("issued_at"))
        if issued_at is None or issued_at > as_of_dt:
            continue
        disclosed = ev.parse_iso(safe.get("disclosed_at"))
        visibility = str(safe.get("visibility") or "reader").lower()
        provenance.append(make_provenance(
            source_type="attestation_claim", source_id=safe.get("claim_id"),
            source_identity={
                "claim_id": safe.get("claim_id"), "root_claim_id": safe.get("root_claim_id"),
                "case_id": safe.get("case_id"),
            },
            occurred_at=issued_at, observed_at=issued_at, acquired_at=issued_at,
            disclosed_at=disclosed,
            visibility="public" if visibility == "public" else visibility,
            authorization_scope="public" if visibility == "public" else "attestation_readers",
            version=safe.get("version"),
            relation=("correction" if (safe.get("corrects_claim_id") or safe.get("supersedes_claim_id")) else "original"),
            supersedes=safe.get("supersedes_claim_id"), corrects=safe.get("corrects_claim_id"),
            superseded_by=safe.get("superseded_by_claim_id"),
            details={
                "issuer_id": safe.get("issuer_id"), "signer_id": safe.get("signer_id"),
                "statement_kind": safe.get("statement_kind"), "conclusion": safe.get("conclusion"),
                "proposition_id": safe.get("proposition_id"),
                "validity_status": safe.get("validity_status"),
                "supersedes_claim_id": safe.get("supersedes_claim_id"),
                "corrects_claim_id": safe.get("corrects_claim_id"),
                "superseded_by_claim_id": safe.get("superseded_by_claim_id"),
            },
        ))
    detail = {
        "claim": "issued", "principal": principal_norm,
        "matched_claims": [{"claim": i["claim"], "matched_role": i["matched_role"]} for i in matched],
        "readable_claims": safe_claims if cid is not None or len(safe_claims) <= 20 else safe_claims[:20],
        "reader": "internal" if ev.is_internal_observer(observer) else "observer_scope",
    }
    coverage_sources = [{"name": "attestation_registry", "kind": "claim_registry", "complete": True, "adapter": "attestation"}]
    if matched:
        status, reason_code = _CS, None
        occurred = claim_true = True
        unknowns: list[str] = []
        summary = "A signed/issued attestation claim by the specified principal occurred within the covered window."
        coverage = make_coverage(scope="attestation_claim_registry", complete=True, period=period_obj, sources=coverage_sources, notes=["evidence/material contents and references are never copied into this result"], authorization_scope="attestation_readers")
    elif cid is not None and readable_before_cutoff and not matched:
        # A readable claim exists, but not by the requested principal or not in
        # the requested period: the per-claim registry record is authoritative.
        if principal_match_outside or principal_norm is None:
            reason_code = "issued_outside_period"
            summary = "The claim was issued outside the requested period."
        elif mismatched_issuer:
            reason_code = "principal_mismatch"
            summary = "The claim was issued by a different principal than requested."
        else:
            reason_code = "issued_outside_period"
            summary = "The claim was issued outside the requested period."
        status = _CNO
        occurred = claim_true = False
        unknowns = []
        coverage = make_coverage(scope="attestation_claim_registry", complete=True, period=period_obj, sources=coverage_sources, authorization_scope="attestation_readers")
    elif period_obj.not_due and safe_claims:
        status, reason_code = _NYD, "period_not_elapsed"
        occurred = claim_true = None
        unknowns = ["the requested period has not fully elapsed by as_of"]
        summary = "The requested period is not yet due; no matching claim was observed so far."
        coverage = make_coverage(scope="attestation_claim_registry", complete=False, period=period_obj, sources=coverage_sources, gaps=["period_not_elapsed"], authorization_scope="attestation_readers")
    else:
        status, reason_code = _CNF, "no_matching_claim_observed"
        occurred = claim_true = None
        unknowns = ["no readable matching claim was found; limited claim records cannot prove an absolute non-issuance"]
        summary = "No readable matching attestation claim was found within the covered window."
        coverage = make_coverage(scope="attestation_claim_registry", complete=False, period=period_obj, sources=coverage_sources, gaps=["claim_records_are_limited"], authorization_scope="attestation_readers")
    return build_result(
        fact_type=ev.FACT_STATEMENT_ISSUED, observer=observer, target=target,
        period=period_obj, as_of=as_of_dt, status=status, detail=_clean(detail),
        provenance=provenance, coverage=coverage, unknowns=unknowns, summary=summary,
        occurred=occurred, claim_true=claim_true, reason_code=reason_code,
    )


_WORLD_PUBLIC_FIELDS = (
    "fact_key", "public_fact_id", "status", "kind", "subject", "scope", "occurred_at",
    "disclosed_at", "relation", "version", "summary", "market_reference",
    "news_card_id", "news_variant_id", "as_candidate",
)
_WORLD_INTERNAL_FIELDS = (
    "fact_key", "status", "happened", "version", "record_id", "kind", "subject", "scope",
    "occurred_at", "planned_at", "recorded_at", "source_type", "visibility",
    "supersedes_record_id", "as_candidate", "published_version", "disclosed_at",
    "relation", "publication_relation", "news_card_id", "news_variant_id", "public_fact_id",
)


def verify_world_event(
    observer: object, *, fact_key: str, claim: str = "occurred",
    period: Mapping[str, Any] | None = None, as_of: Any = None,
) -> dict[str, Any]:
    """Whether a world event occurred (internal truth) or was publicly disclosed.

    Uses the separately owned ``services.world_facts`` through a lazy adapter.
    Future candidates and undisclosed facts are never treated as occurred for
    public observers; internal/system observers can see candidate/undisclosed
    status distinctly.  When the module is not installed the result is
    ``RECORD_UNAVAILABLE`` with the plugin point.
    """
    key = str(fact_key or "").strip()
    if not key:
        raise FactQueryError("fact_key is required")
    claim = str(claim or "occurred").strip().lower()
    if claim not in {"occurred", "disclosed"}:
        raise FactQueryError("world_event claim must be 'occurred' or 'disclosed'")
    as_of_dt, period_obj = _time_args(period, as_of)
    internal = ev.is_internal_observer(observer)
    target = {"fact_key": key, "claim": claim}
    try:
        raw = ev.run_adapter(ev.FACT_WORLD_EVENT, {
            "observer": ev.observer_key(observer), "fact_key": key, "claim": claim,
            "as_of": as_of_dt, "period": period_obj, "internal": internal,
        })
    except AdapterNotAvailable as exc:
        return _plugin_unavailable(ev.FACT_WORLD_EVENT, observer, target, period_obj, as_of_dt, exc.info)
    if raw.get("not_found") or raw.get("denied"):
        return denied_result(
            fact_type=ev.FACT_WORLD_EVENT, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt,
        )
    fact = raw.get("fact") if isinstance(raw.get("fact"), Mapping) else None
    state = raw.get("state")
    if state is None and isinstance(fact, Mapping):
        state = fact.get("status")
    state_u = str(state or "").upper() or None
    state_u = state_u.upper() if state_u else None
    occurred_at = ev.parse_iso((fact or {}).get("occurred_at")) if fact else None
    disclosed_at = ev.parse_iso((fact or {}).get("disclosed_at")) if fact else None
    public_visible = bool(fact) and state_u in {"PUBLISHED", "RETRACTED"}
    # Public viewers never see internal candidates/undisclosed facts.
    if not internal and not public_visible:
        return build_result(
            fact_type=ev.FACT_WORLD_EVENT, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt, status=_CNF, reason_code="no_public_world_fact_record",
            detail={"claim": claim, "public_record_available": False, "internal_state_withheld": True},
            provenance=[],
            coverage=make_coverage(
                scope="world_fact_publications", complete=False, period=period_obj,
                sources=[{"name": "world_fact_publications", "kind": "published_projection", "complete": False}],
                gaps=["world_records_are_not_an_exhaustive_public_log", "internal_candidate_or_undisclosed_fact_not_readable"],
                notes=["candidates, future branches and undisclosed world facts are not public evidence"],
                authorization_scope="public",
            ),
            unknowns=["no public world-fact publication is readable at as_of; internal state is withheld"],
            summary="No public world-fact record supports the claim at as_of.",
        )
    if internal:
        detail_fields = {k: fact.get(k) for k in _WORLD_INTERNAL_FIELDS if k in fact} if fact else {}
        if fact:
            detail_fields["publications_count"] = len(fact.get("publications") or []) if isinstance(fact.get("publications"), list) else None
        detail = {"claim": claim, "state": state_u, "fact": _clean(detail_fields), "internal": True, "candidate": state_u == "CANDIDATE"}
        visibility, auth_scope, source_type = "internal", "internal_system", "world_fact_record"
        source_id = str((fact or {}).get("record_id") or (fact or {}).get("fact_key") or key)
        source_identity = {"fact_key": key, "version": (fact or {}).get("version"), "record_id": (fact or {}).get("record_id")}
    else:
        detail_fields = {k: fact.get(k) for k in _WORLD_PUBLIC_FIELDS if k in fact}
        detail = {"claim": claim, "state": state_u, "fact": _clean(detail_fields), "internal": False}
        visibility, auth_scope, source_type = "public", "public", "world_fact_publication"
        source_id = str((fact or {}).get("public_fact_id") or (fact or {}).get("fact_key") or key)
        source_identity = {
            "fact_key": key, "public_fact_id": (fact or {}).get("public_fact_id"),
            "news_variant_id": (fact or {}).get("news_variant_id"), "news_card_id": (fact or {}).get("news_card_id"),
        }
    provenance = []
    if fact:
        provenance.append(make_provenance(
            source_type=source_type, source_id=source_id, source_identity=source_identity,
            occurred_at=occurred_at, observed_at=occurred_at if internal else disclosed_at,
            acquired_at=disclosed_at if (disclosed_at and not internal) else occurred_at,
            disclosed_at=disclosed_at, visibility=visibility, authorization_scope=auth_scope,
            version=(fact or {}).get("version"), relation=str((fact or {}).get("relation") or "original").lower(),
            supersedes=(fact or {}).get("supersedes_record_id"),
            details=detail_fields if internal else {k: detail_fields.get(k) for k in _WORLD_PUBLIC_FIELDS if k in detail_fields},
        ))
    sources = [{"name": "world_facts", "kind": "world_fact_registry" if internal else "published_projection", "complete": internal or public_visible}]
    occurred: bool | None = None
    claim_true: bool | None = None
    unknowns: list[str] = []
    gaps: list[str] = []
    reason_code: str | None = None
    happened = (fact or {}).get("happened") if internal else None
    if state_u == "CANDIDATE":
        status, reason_code = _NYD, "world_candidate_not_yet_occurred"
        occurred, claim_true = False, False
        unknowns = ["candidate/future branch has not occurred; it may change before any event"]
        summary = "The world plot is still a candidate/future branch, not an occurred event."
        coverage = make_coverage(scope="world_facts_internal", complete=False, period=period_obj, sources=sources, gaps=["candidate_not_occurred"], authorization_scope="internal_system")
    elif state_u == "RETRACTED":
        status, reason_code = (_INSUF if internal else _CNF), "world_fact_retracted"
        occurred = claim_true = None
        unknowns = ["the recorded world fact was retracted; occurrence cannot be confirmed from this record"]
        summary = "The world fact record was retracted and cannot support an occurrence claim."
        coverage = make_coverage(scope="world_facts_internal" if internal else "world_fact_publications", complete=False, period=period_obj, sources=sources, gaps=["retracted"], authorization_scope=auth_scope)
    elif state_u == "UNDISCLOSED":
        if claim == "disclosed":
            status, reason_code = _CNF, "world_fact_not_disclosed"
            occurred = claim_true = None
            unknowns = ["the world fact is not publicly disclosed by as_of"]
            summary = "No public disclosure of this world fact is available by as_of."
            coverage = make_coverage(scope="world_fact_publications", complete=False, period=period_obj, sources=sources, gaps=["not_disclosed"], authorization_scope="internal_system")
            provenance = []
        elif happened is True:
            if occurred_at is not None and period_obj.includes(occurred_at):
                status, reason_code = _CS, None
                occurred = claim_true = True
                summary = "Internal world-fact records confirm the event occurred within the covered window (not yet publicly disclosed)."
                coverage = make_coverage(scope="world_facts_internal", complete=True, period=period_obj, sources=sources, notes=["internal occurrence truth; public disclosure is separate"], authorization_scope="internal_system")
            elif occurred_at is None:
                status, reason_code = _INSUF, "world_fact_time_missing"
                occurred = claim_true = None
                unknowns = ["the world fact has no valid occurrence time"]
                summary = "The world fact's occurrence time is missing; cannot place it in the period."
                coverage = make_coverage(scope="world_facts_internal", complete=False, period=period_obj, sources=sources, gaps=["time_missing"], authorization_scope="internal_system")
            else:
                status, reason_code = _CNO, "occurred_outside_period"
                occurred = claim_true = False
                summary = "Internal world-fact records place the event outside the requested period."
                coverage = make_coverage(scope="world_facts_internal", complete=True, period=period_obj, sources=sources, notes=["single recorded occurrence time is outside the requested half-open window"], authorization_scope="internal_system")
        else:
            status, reason_code = (_NYD, "world_fact_not_yet_occurred") if happened is False else (_INSUF, "world_fact_happened_unknown")
            occurred = False if happened is False else None
            claim_true = False if happened is False else None
            unknowns = ["the undisclosed world fact has not occurred or its happened flag is unavailable"]
            summary = "The undisclosed world fact is not confirmed as occurred."
            coverage = make_coverage(scope="world_facts_internal", complete=False, period=period_obj, sources=sources, gaps=["not_occurred_or_unknown"], authorization_scope="internal_system")
    elif state_u == "PUBLISHED":
        happened_false = internal and claim == "occurred" and happened is False
        target_time = disclosed_at if claim == "disclosed" else occurred_at
        relevant = (not happened_false) and target_time is not None and period_obj.includes(target_time)
        if happened_false:
            status, reason_code = _CNF, "world_fact_happened_false"
            occurred = claim_true = None
            unknowns = ["the internal record marks happened=false; occurrence is not confirmed"]
            summary = "The readable world-fact record does not confirm that the event occurred."
            coverage = make_coverage(scope="world_facts_internal", complete=False, period=period_obj, sources=sources, gaps=["happened_false"], authorization_scope="internal_system")
        elif relevant:
            status, reason_code = _CS, None
            occurred = claim_true = True
            summary = ("The world event was publicly disclosed within the covered window."
                       if claim == "disclosed" else "The world event is confirmed occurred within the covered window.")
            coverage = make_coverage(
                scope="world_facts_internal" if internal else "world_fact_publications",
                complete=True, period=period_obj, sources=sources,
                notes=["public evidence is limited to published/approved projection; internal attributes are withheld from public" if not internal else "internal world-fact record"],
                authorization_scope=auth_scope,
            )
            provenance = [p for p in provenance]
        else:
            if period_obj.not_due:
                status, reason_code = _NYD, "period_not_elapsed"
                unknowns = ["the requested period has not fully elapsed by as_of"]
                summary = "The requested period is not yet due; no occurrence/disclosure was recorded in it so far."
                coverage = make_coverage(scope="world_facts_internal" if internal else "world_fact_publications", complete=False, period=period_obj, sources=sources, gaps=["period_not_elapsed"], authorization_scope=auth_scope)
            else:
                status, reason_code = (_CNO if (internal and target_time is not None) else _CNF), "occurred_outside_period" if internal else "no_public_world_fact_in_period"
                occurred = False if status == _CNO else None
                claim_true = occurred
                unknowns = [] if status == _CNO else ["limited public world records cannot prove non-occurrence outside a fixed recorded time"]
                summary = "The recorded world event occurrence/disclosure is outside the requested period." if status == _CNO else "No public world-fact record places the event/disclosure in the covered window."
                coverage = make_coverage(scope="world_facts_internal" if internal else "world_fact_publications", complete=status == _CNO, period=period_obj, sources=sources, authorization_scope=auth_scope)
    else:
        status, reason_code = _CNF, "world_fact_not_found"
        occurred = claim_true = None
        unknowns = ["no readable world-fact record exists for this key; world records are not exhaustive"]
        summary = "No readable world-fact record was found for this key."
        coverage = make_coverage(scope="world_fact_publications", complete=False, period=period_obj, sources=sources, gaps=["fact_not_registered"], authorization_scope=auth_scope)
    return build_result(
        fact_type=ev.FACT_WORLD_EVENT, observer=observer, target=target,
        period=period_obj, as_of=as_of_dt, status=status, detail=_clean(detail),
        provenance=provenance, coverage=coverage, unknowns=unknowns, summary=summary,
        occurred=occurred, claim_true=claim_true, reason_code=reason_code,
    )
