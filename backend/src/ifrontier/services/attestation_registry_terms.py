"""Terms, challenge/review policy and disclosure policy normalisation for attestation."""

from __future__ import annotations

from typing import Any, Mapping

from ifrontier.services.account_authority import account_controller_actors, normalize_identity
from ifrontier.services.attestation_registry_common import (
    AttestationValidationError,
    DEFAULT_PROTOCOL_VERSION,
    DEFAULT_REVIEWER_ID,
    MODE_EXCEPTION,
    MODES,
    MODE_PERIODIC,
    SERVICE_ACTIVE,
    ServiceUnavailableError,
    _bool_value,
    _digest,
    _float_value,
    _int_value,
    _iso,
    _json_mapping,
    _load_service,
    _normalize_identity,
    _parse_dt,
    _str_list,
    same_identity,
)


_MODE_DEFAULT_WINDOW = 3600
_DEFAULT_MATERIAL_WAIT = 3600
_MAX_REVIEW_LEVELS = 2


def _normalize_eligible_threshold(raw: Any) -> list[str]:
    values = _str_list(raw if raw is not None else ["PARTIES"], name="challenge_eligible")
    if not values:
        values = ["PARTIES"]
    out: list[str] = []
    for value in values:
        token = value.strip()
        upper = token.upper()
        if upper in {"ANY", "PARTIES", "CLIENT_ONLY"}:
            out.append(upper)
        else:
            out.append(normalize_identity(token))
    return out


def _normalize_payout_to(value: Any) -> str:
    raw = str(value or "CHALLENGER").strip()
    upper = raw.upper()
    if upper in {"CHALLENGER", "CLIENT"}:
        return upper
    norm = normalize_identity(raw)
    if not norm:
        raise AttestationValidationError("payout_to is invalid")
    if ":" not in norm:
        norm = f"user:{norm}"
    return norm


def _normalize_challenge_rule(
    raw: Any,
    *,
    name: str,
    default_payer: str,
    allow_payout: bool,
    allow_forfeit: bool,
) -> dict[str, Any]:
    body = _json_mapping(raw, name=name)
    review_fee = _float_value(body.get("review_fee"), name=f"{name}.review_fee", default=0.0)
    payer = str(body.get("review_fee_payer") or default_payer).strip().upper()
    if payer not in {"CHALLENGER", "SERVICE", "SPLIT"}:
        raise AttestationValidationError(f"{name}.review_fee_payer must be CHALLENGER, SERVICE or SPLIT")
    challenger_fee = 0.0
    service_fee = 0.0
    if review_fee > 0:
        if payer == "CHALLENGER":
            challenger_fee = review_fee
        elif payer == "SERVICE":
            service_fee = review_fee
        else:
            raw_challenger = body.get("challenger_fee")
            if raw_challenger is None:
                challenger_fee = round(review_fee / 2.0, 2)
            else:
                challenger_fee = _float_value(raw_challenger, name=f"{name}.challenger_fee", default=0.0)
            challenger_fee = min(challenger_fee, review_fee)
            service_fee = round(review_fee - challenger_fee, 2)
    payout_amount = 0.0
    client_share = 0.0
    payout_to = "CHALLENGER"
    forfeit = 0.0
    if allow_payout:
        payout_amount = _float_value(
            body.get("payout_amount"), name=f"{name}.payout_amount", default=0.0
        )
        client_share = _float_value(
            body.get("client_share"), name=f"{name}.client_share", default=0.0
        )
        payout_to = _normalize_payout_to(body.get("payout_to"))
    if allow_forfeit:
        forfeit = _float_value(
            body.get("forfeit_to_service"), name=f"{name}.forfeit_to_service", default=0.0
        )
    return {
        "review_fee": review_fee,
        "review_fee_payer": payer,
        "challenger_fee": challenger_fee,
        "service_fee": service_fee,
        "forfeit_to_service": forfeit,
        "payout_to": payout_to,
        "payout_amount": payout_amount,
        "client_share": client_share,
    }


def _normalize_policy(
    request: Mapping[str, Any],
    *,
    client_id: str,
    service: Mapping[str, Any],
    guarantee_limit: float,
    challenge_deposit: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Normalise challenge/review/disclosure policy and derived deposits.

    Returns ``(policy, adapter_policy)``.  Experimental values live in the
    accepted case terms only; nothing here is a global rule.
    """
    cp_in = _json_mapping(request.get("challenge_policy"), name="challenge_policy")
    rp_in = _json_mapping(request.get("review_policy"), name="review_policy")

    window = _int_value(
        request.get("challenge_window_seconds", cp_in.get("window_seconds")),
        name="challenge_window_seconds",
        default=_MODE_DEFAULT_WINDOW,
    )
    deposit_requested = _float_value(
        request.get("challenge_deposit", cp_in.get("deposit", challenge_deposit)),
        name="challenge_deposit",
        default=0.0,
    )
    if challenge_deposit > deposit_requested:
        deposit_requested = challenge_deposit
    eligible = _normalize_eligible_threshold(
        request.get("challenge_eligible", cp_in.get("eligible", ["PARTIES"]))
    )
    max_challenges = _int_value(
        cp_in.get("max_challenges", request.get("max_challenges")),
        name="max_challenges",
        default=1,
        minimum=1,
    )
    uphold_rule = _normalize_challenge_rule(
        cp_in.get("on_uphold"),
        name="challenge_policy.on_uphold",
        default_payer="CHALLENGER",
        allow_payout=False,
        allow_forfeit=True,
    )
    overturn_rule = _normalize_challenge_rule(
        cp_in.get("on_overturn"),
        name="challenge_policy.on_overturn",
        default_payer="SERVICE",
        allow_payout=True,
        allow_forfeit=False,
    )
    insufficient_rule = _normalize_challenge_rule(
        cp_in.get("on_insufficient"),
        name="challenge_policy.on_insufficient",
        default_payer="SPLIT",
        allow_payout=False,
        allow_forfeit=False,
    )
    # Experimental (default off): accept a challenge filed after the claim's
    # ordinary challenge window but within the agreed responsibility period.
    # This is per-case accepted terms only; it is not a global rule.  Old LATE
    # semantics stay the same whenever ``allow`` is absent/false.
    late_in = _json_mapping(cp_in.get("late_evidence"), name="challenge_policy.late_evidence")
    late_track = str(late_in.get("track") or "LATE_EVIDENCE").strip().upper()
    if late_track not in {"LATE_EVIDENCE", "RESPONSIBILITY"}:
        raise AttestationValidationError(
            "challenge_policy.late_evidence.track must be LATE_EVIDENCE or RESPONSIBILITY"
        )
    late_evidence = {
        "allow": _bool_value(late_in.get("allow"), default=False),
        "track": late_track,
    }

    review_mode = str(
        rp_in.get("mode") or request.get("review_mode") or "INDEPENDENT"
    ).strip().upper()
    if review_mode not in {"INDEPENDENT", "SELF_FINAL"}:
        raise AttestationValidationError("review_policy.mode must be INDEPENDENT or SELF_FINAL")
    reviewer_id = rp_in.get("reviewer_service_id") or request.get("reviewer_service_id")
    if review_mode == "SELF_FINAL":
        reviewer_id = None
        for rule_name, rule in (
            ("on_uphold", uphold_rule),
            ("on_overturn", overturn_rule),
            ("on_insufficient", insufficient_rule),
        ):
            if rule["review_fee"] > 0:
                raise AttestationValidationError(
                    f"review_fee in {rule_name} requires an independent reviewer"
                )
    else:
        reviewer_id = str(reviewer_id or service.get("reviewer_service_id") or DEFAULT_REVIEWER_ID)
        reviewer_id = _normalize_identity(reviewer_id, name="reviewer_service_id")

    allow_appeal = _bool_value(rp_in.get("allow_appeal", request.get("allow_appeal")), default=False)
    max_levels = _int_value(
        rp_in.get("max_review_levels", request.get("max_review_levels")),
        name="max_review_levels",
        default=1,
        minimum=1,
    )
    if max_levels > _MAX_REVIEW_LEVELS:
        raise AttestationValidationError(
            f"max_review_levels cannot exceed {_MAX_REVIEW_LEVELS} (no recursive arbitration)"
        )
    if allow_appeal and max_levels < 2:
        max_levels = 2
    appeal_window = _int_value(
        rp_in.get("appeal_window_seconds", request.get("appeal_window_seconds")),
        name="appeal_window_seconds",
        default=window if allow_appeal else 0,
    )
    if allow_appeal and appeal_window <= 0:
        raise AttestationValidationError("appeal_window_seconds must be positive when appeals are allowed")

    # Deposits must cover every challenger-borne obligation across outcomes.
    required_deposit = max(
        deposit_requested,
        uphold_rule["challenger_fee"] + uphold_rule["forfeit_to_service"],
        overturn_rule["challenger_fee"],
        insufficient_rule["challenger_fee"],
    )
    # Guarantee must cover every service-borne liability across outcomes.
    required_guarantee = max(
        overturn_rule["payout_amount"] + overturn_rule["client_share"] + overturn_rule["service_fee"],
        insufficient_rule["service_fee"],
        uphold_rule["service_fee"],
    )
    if required_guarantee > guarantee_limit + 1e-9:
        raise AttestationValidationError(
            "guarantee_limit is too low for the configured result-liability policy "
            f"(needs at least {required_guarantee})"
        )

    visibility = str(request.get("visibility") or "CASE_PARTIES").strip().upper()
    if visibility not in {"CASE_PARTIES", "PRIVATE"}:
        raise AttestationValidationError(
            "case statement visibility must be CASE_PARTIES or PRIVATE; "
            "use disclose_statement for explicit public disclosure"
        )
    authorized_readers = [normalize_identity(v) for v in _str_list(request.get("authorized_readers"), name="authorized_readers")]
    disclosure_authorizers = [
        normalize_identity(v)
        for v in _str_list(request.get("disclosure_authorizers"), name="disclosure_authorizers")
    ]
    if client_id not in disclosure_authorizers:
        disclosure_authorizers.insert(0, client_id)
    allowed_submitters = [
        normalize_identity(v)
        for v in _str_list(request.get("allowed_material_submitters"), name="allowed_material_submitters")
    ]

    adapter_policy = _json_mapping(request.get("adapter_policy"), name="adapter_policy")
    material_limit = _int_value(
        request.get("material_request_limit", adapter_policy.get("material_request_limit")),
        name="material_request_limit",
        default=0,
    )
    material_wait = _int_value(
        request.get("material_wait_seconds", adapter_policy.get("material_wait_seconds")),
        name="material_wait_seconds",
        default=_DEFAULT_MATERIAL_WAIT,
    )
    policy = {
        "visibility": visibility,
        "authorized_readers": authorized_readers,
        "disclosure_authorizers": disclosure_authorizers,
        "public_disclosure_allowed": _bool_value(request.get("public_disclosure_allowed"), default=False),
        "allowed_material_submitters": allowed_submitters,
        "material_request_limit": material_limit,
        "material_wait_seconds": material_wait,
        "allow_degrade_guarantee": _bool_value(request.get("allow_degrade_guarantee"), default=False),
        "challenge": {
            "eligible": eligible,
            "deposit": round(required_deposit, 6),
            "deposit_requested": deposit_requested,
            "window_seconds": window,
            "max_challenges": max_challenges,
            "on_uphold": uphold_rule,
            "on_overturn": overturn_rule,
            "on_insufficient": insufficient_rule,
            "late_evidence": late_evidence,
        },
        "review": {
            "mode": review_mode,
            "reviewer_service_id": reviewer_id,
            "max_review_levels": max_levels,
            "allow_appeal": allow_appeal,
            "appeal_window_seconds": appeal_window,
        },
        "max_service_liability": required_guarantee,
    }
    return policy, adapter_policy


def _normalize_terms(
    request: Mapping[str, Any],
    *,
    service: Mapping[str, Any],
    client_id: str,
) -> dict[str, Any]:
    """Validate a client order request and return immutable accepted terms."""
    if not isinstance(request, Mapping):
        raise AttestationValidationError("request must be an object")
    mode = str(request.get("mode") or "").strip().upper()
    if mode not in MODES:
        raise AttestationValidationError(f"mode must be one of {sorted(MODES)}")
    capabilities = {str(c).upper() for c in (service.get("capabilities") or [])}
    if mode not in capabilities:
        raise AttestationValidationError(f"service {service['service_id']} does not offer mode {mode}")

    subject_id = _normalize_identity(request.get("subject_id"), name="subject_id")
    object_ref = str(request.get("object_ref") or "").strip()
    if not object_ref:
        raise AttestationValidationError("object_ref is required (e.g. contract:<id> or business:<id>)")
    proposition_id = str(request.get("proposition_id") or "").strip()
    if not proposition_id:
        raise AttestationValidationError("proposition_id is required")
    proposition_text = str(request.get("proposition_text") or "").strip()
    if not proposition_text:
        raise AttestationValidationError("proposition_text is required")
    raw_def = _json_mapping(request.get("proposition_definition"), name="proposition_definition")
    definition = str(raw_def.get("definition") or "").strip() or proposition_text
    positive_examples = _str_list(raw_def.get("positive_examples"), name="proposition_definition.positive_examples")
    negative_examples = _str_list(raw_def.get("negative_examples"), name="proposition_definition.negative_examples")
    scope_notes = str(raw_def.get("scope_notes") or "").strip()
    proposition_definition = {
        "definition": definition,
        "positive_examples": positive_examples,
        "negative_examples": negative_examples,
        "scope_notes": scope_notes,
    }

    obs_start_dt = _parse_dt(request.get("observation_start"), name="observation_start")
    obs_end_dt = _parse_dt(request.get("observation_end"), name="observation_end")
    if obs_end_dt <= obs_start_dt:
        raise AttestationValidationError("observation_end must be after observation_start")
    observation_start = _iso(obs_start_dt)
    observation_end = _iso(obs_end_dt)

    protocol_default = str(service.get("protocol_version") or DEFAULT_PROTOCOL_VERSION)
    supported_protocols = {protocol_default}
    supported_protocols.update(str(p) for p in (service.get("terms") or {}).get("supported_protocols") or [])
    protocol_version = str(request.get("protocol_version") or protocol_default).strip()
    if protocol_version not in supported_protocols:
        raise AttestationValidationError(
            f"protocol_version {protocol_version!r} is not supported by service {service['service_id']}"
        )

    pricing = service.get("pricing") or {}
    fee_default = pricing.get("one_time_fee", pricing.get("fee", 0.0))
    fee = _float_value(request.get("fee", fee_default), name="fee", default=0.0)
    fee_payer = normalize_identity(request.get("fee_payer") or client_id)
    if not fee_payer:
        raise AttestationValidationError("fee_payer is invalid")
    controllers = account_controller_actors(fee_payer)
    if fee > 0 and not any(same_identity(client_id, c) for c in controllers):
        raise AttestationValidationError(
            "fee_payer must be controlled by the client; third-party sponsorship is not supported in this prototype"
        )

    guarantee_limit = _float_value(request.get("guarantee_limit"), name="guarantee_limit", default=0.0)
    declared_limit = float(service.get("liability_limit") or 0.0)
    if declared_limit > 0 and guarantee_limit > declared_limit + 1e-9:
        raise AttestationValidationError(
            f"guarantee_limit exceeds service {service['service_id']} declared liability_limit {declared_limit}"
        )
    challenge_deposit = _float_value(request.get("challenge_deposit"), name="challenge_deposit", default=0.0)
    policy, adapter_policy = _normalize_policy(
        request,
        client_id=client_id,
        service=service,
        guarantee_limit=guarantee_limit,
        challenge_deposit=challenge_deposit,
    )

    interval = request.get("report_interval_seconds")
    if mode == MODE_PERIODIC:
        interval_int = _int_value(interval, name="report_interval_seconds", default=0, minimum=1)
    else:
        interval_int = _int_value(interval, name="report_interval_seconds", default=0, minimum=0) or None
    grace = _int_value(request.get("report_grace_seconds"), name="report_grace_seconds", default=0)
    default_miss_after = int(interval_int) if interval_int else 0
    miss_after = _int_value(
        request.get("report_miss_after_seconds"),
        name="report_miss_after_seconds",
        default=default_miss_after,
    )
    responsibility = _int_value(
        request.get("responsibility_period_seconds"), name="responsibility_period_seconds", default=0
    )
    late_evidence_policy = (policy.get("challenge") or {}).get("late_evidence") or {}
    if late_evidence_policy.get("allow"):
        # Experimental per-case terms: late evidence / responsibility review is
        # only meaningful when the accepted terms actually grant a separate
        # responsibility period after the ordinary challenge window.  No
        # global default is implied and NO_OBJECTION keeps its existing LATE
        # semantics.
        if responsibility <= 0:
            raise AttestationValidationError(
                "challenge_policy.late_evidence.allow requires responsibility_period_seconds > 0"
            )
        if mode not in {MODE_PERIODIC, MODE_EXCEPTION}:
            raise AttestationValidationError(
                "challenge_policy.late_evidence is only supported for PERIODIC and EXCEPTION cases"
            )
        if int((policy.get("challenge") or {}).get("window_seconds") or 0) <= 0:
            raise AttestationValidationError(
                "challenge_policy.late_evidence.allow requires challenge_window_seconds > 0"
            )
    policy["report"] = {
        "interval_seconds": interval_int,
        "grace_seconds": grace,
        "miss_after_seconds": miss_after,
        "responsibility_period_seconds": responsibility,
    }

    authorization_readers = list(policy["authorized_readers"])
    terms = {
        "mode": mode,
        "subject_id": subject_id,
        "object_ref": object_ref,
        "proposition_id": proposition_id,
        "proposition_text": proposition_text,
        "proposition_definition": proposition_definition,
        "observation_start": observation_start,
        "observation_end": observation_end,
        "protocol_version": protocol_version,
        "fee": fee,
        "fee_payer": fee_payer,
        "guarantee_limit": guarantee_limit,
        "challenge_deposit": policy["challenge"]["deposit"],
        "visibility": policy["visibility"],
        "authorized_readers": authorization_readers,
        "allowed_material_submitters": policy["allowed_material_submitters"],
        "challenge_window_seconds": policy["challenge"]["window_seconds"],
        "report_grace_seconds": grace,
        "report_miss_after_seconds": miss_after,
        "responsibility_period_seconds": responsibility,
        "report_interval_seconds": interval_int,
        "allow_degrade_guarantee": policy["allow_degrade_guarantee"],
        "material_request_limit": policy["material_request_limit"],
        "material_wait_seconds": policy["material_wait_seconds"],
        "public_disclosure_allowed": policy["public_disclosure_allowed"],
        "metadata": _json_mapping(request.get("metadata"), name="metadata"),
    }
    return {
        "terms": terms,
        "policy": policy,
        "adapter_policy": adapter_policy,
        "request_digest": _digest({"request": dict(request)}),
    }


def _validate_reviewer_ready(service: Mapping[str, Any], policy: Mapping[str, Any]) -> dict[str, Any] | None:
    """Verify the independent reviewer is a distinct, active service."""
    review = policy.get("review") or {}
    if str(review.get("mode") or "").upper() == "SELF_FINAL":
        return None
    reviewer_id = str(review.get("reviewer_service_id") or "")
    if not reviewer_id:
        raise AttestationValidationError("independent review requires a reviewer_service_id")
    if same_identity(reviewer_id, service["service_id"]):
        raise AttestationValidationError(
            "independent reviewer must be a different service identity (use SELF_FINAL to make C final)"
        )
    reviewer = _load_service(reviewer_id)
    if reviewer is None or str(reviewer.get("status")) != SERVICE_ACTIVE:
        raise ServiceUnavailableError("independent reviewer selected for this case is not available")
    return reviewer


def _validate_case_terms_against_service(service: Mapping[str, Any], terms: Mapping[str, Any], policy: Mapping[str, Any]) -> None:
    """Re-check offer terms at acceptance time (pricing/bond checks are separate)."""
    mode = str(terms.get("mode") or "").upper()
    if mode not in {str(c).upper() for c in (service.get("capabilities") or [])}:
        raise AttestationValidationError(f"service {service['service_id']} does not offer mode {mode}")
    _validate_reviewer_ready(service, policy)
