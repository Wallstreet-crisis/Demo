"""Public/observer-entitled data collection and guarantee layering for credit history.

Read-only over existing records.  Statements/cases/challenges/payments are read
through public ``AttestationService`` methods; candidate enumeration, contract
events/ledger links and bond reservations use read-only SELECT helpers.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

from ifrontier.infra.sqlite import credit_history_read as reader
from ifrontier.services import credit_history_contracts as contract_views
from ifrontier.services import credit_history_summary as summary
from ifrontier.services import credit_history_views as views
from ifrontier.services.account_authority import account_readable_by
from ifrontier.services.attestation_reference import extract_contract_bindings
from ifrontier.services.attestation_services import AttestationService
from ifrontier.services.credit_history_guarantees import _bond_capacity_as_of
from ifrontier.services.credit_history_core import (
    _claim_is_visible_public,
    _observer_variants,
    _reservation_state_as_of,
    _sanitize_claim_view,
)
from ifrontier.services.explanations.access import contract_readable_by


def _contract_row_view(raw: Mapping[str, Any]) -> SimpleNamespace:
    """Attribute view over an already-loaded ``load_contract_candidates`` row.

    ``contract_readable_by`` only needs the party/creator fields; reusing the
    decoded candidate avoids a second ``get_contract`` query per contract.
    """

    return SimpleNamespace(
        parties=raw.get("parties") or [],
        required_signers=raw.get("required_signers") or [],
        signed_parties=raw.get("signed_parties") or [],
        invited_parties=raw.get("invited_parties") or [],
        creator_id=raw.get("creator_id"),
    )


def _public_claim_role(meta: Mapping[str, Any], subject: Mapping[str, Any], linked_service_ids: set[str]) -> tuple[str, bool]:
    subject_hit = str(meta.get("case_subject_id") or "").strip().lower() in subject["match_variants"]
    issuer_hit = (
        str(meta.get("case_service_id") or "").strip().lower() in linked_service_ids
        or str(meta.get("issuer_id") or "").strip().lower() in linked_service_ids
    )
    if subject_hit and issuer_hit:
        role = "subject_and_issuer"
    elif subject_hit:
        role = "subject_of_statement"
    elif issuer_hit:
        role = "issuer_service" if subject["kind"] == "service" else "operator_of_issuing_service"
    else:
        role = "participant"
    return role, subject_hit


def _collect_public(
    svc: AttestationService,
    subject: Mapping[str, Any],
    linked_profiles: Sequence[Mapping[str, Any]],
    statuses: Mapping[str, Mapping[str, Any]],
    events_by_sid: Mapping[str, Sequence[Mapping[str, Any]]],
    as_of_dt: datetime,
    as_of_iso: str,
    linked_service_ids: set[str],
) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    sources_checked: list[str] = []
    public_claim_views: dict[str, dict[str, Any]] = {}
    public_claim_meta: dict[str, dict[str, Any]] = {}
    company_state_public: dict[str, Any] | None = None

    if linked_profiles and reader.table_exists("attestation_services"):
        sources_checked.append("attestation_services(public_registration)")

    # -- publicly disclosed attestation statements ---------------------
    if reader.table_exists("attestation_claims") and reader.table_exists("attestation_cases"):
        candidates = reader.load_public_claim_candidates(
            subject["match_variants"], linked_service_ids, as_of_iso=as_of_iso
        )
        sources_checked.append("attestation_claims(public_disclosed)")
        for meta in candidates:
            claim_id = str(meta.get("claim_id") or "")
            try:
                raw = svc.get_claim("public", claim_id, as_of=as_of_iso)
            except ValueError:
                continue
            if not _claim_is_visible_public(raw, as_of_dt):
                continue
            claim = _sanitize_claim_view(raw, as_of_dt)
            # The public projection omits internal visibility metadata; mark it
            # on our copy so the record builder reports public disclosure.
            claim["visibility"] = "PUBLIC"
            role, subject_hit = _public_claim_role(meta, subject, linked_service_ids)
            public_claim_views[claim_id] = claim
            public_claim_meta[claim_id] = {**meta, "subject_role": role, "subject_hit": subject_hit}

        # Public scope only knows public disclosures: a non-public correction
        # or withdrawal must not leak through the old claim's validity status.
        public_ids = set(public_claim_views)
        for claim in public_claim_views.values():
            validity = str(claim.get("validity_status") or "").upper()
            if validity == "SUPERSEDED" and str(claim.get("superseded_by_claim_id") or "") not in public_ids:
                claim["validity_status"] = "ACTIVE"
                claim["superseded_at"] = None
                claim["superseded_by_claim_id"] = None
            elif validity == "WITHDRAWN":
                # No public withdrawal primitive exists; keep the disclosed
                # statement as publicly active and never expose a private
                # withdrawal through the public channel.
                claim["validity_status"] = "ACTIVE"
                claim["withdrawn_at"] = None

        for claim_id, claim in public_claim_views.items():
            meta = public_claim_meta[claim_id]
            prev_id = claim.get("corrects_claim_id") or claim.get("supersedes_claim_id")
            prev = public_claim_views.get(str(prev_id)) if prev_id else None
            record = views.build_statement_record(
                claim,
                as_of_iso=as_of_iso,
                record_visibility="PUBLIC",
                subject_role=str(meta.get("subject_role") or "participant"),
                basis_mode="public",
                previous_conclusion=prev.get("conclusion") if prev else None,
                previous_claim_visible=prev is not None,
                case_subject_is_subject=bool(meta.get("subject_hit")),
            )
            records.append(record)
            withdrawn = views.build_withdrawal_record(
                claim, record_visibility="PUBLIC", subject_role=str(meta.get("subject_role") or "participant")
            )
            if withdrawn is not None:
                records.append(withdrawn)

    # -- approved public company disclosures ---------------------------
    if subject["kind"] == "company":
        if reader.table_exists("company_disclosures"):
            from ifrontier.services import company_facts

            sources_checked.append("company_disclosures(approved_public)")
            symbol = subject["company_symbol"]
            try:
                disclosures = company_facts.list_public_disclosures(symbol, as_of=as_of_dt)
            except Exception:
                disclosures = []
            for disclosure in disclosures:
                records.append(
                    summary.build_company_disclosure_record(
                        disclosure, record_visibility="PUBLIC", subject_role="company"
                    )
                )
            if reader.table_exists("company_facts"):
                try:
                    state = company_facts.get_company_state_at(symbol, as_of=as_of_dt, audience="public")
                except Exception:
                    state = None
                if state is not None:
                    company_state_public = {
                        "status": "known",
                        "state": state.get("state"),
                        "disclosure_id": state.get("disclosure_id"),
                        "occurred_at": views.iso(state.get("occurred_at")),
                        "disclosed_at": views.iso(state.get("disclosed_at")),
                        "audience": "public",
                    }
        if company_state_public is None:
            company_state_public = {"status": "none_visible", "audience": "public"}

    # -- public service lifecycle facts --------------------------------
    if linked_profiles and reader.table_exists("events"):
        sources_checked.append("attestation_service_lifecycle")
        for profile in linked_profiles:
            sid = str(profile.get("service_id") or "")
            role = "service" if subject["kind"] == "service" else "operator_of_service"
            for event in events_by_sid.get(sid.lower(), []):
                occurred = views.parse_iso(event.get("occurred_at"))
                if occurred is None or occurred > as_of_dt:
                    continue
                record = summary.build_service_lifecycle_record(event, record_visibility="PUBLIC", subject_role=role)
                if record is not None:
                    records.append(record)

    return {
        "records": records,
        "public_claim_views": public_claim_views,
        "public_claim_meta": public_claim_meta,
        "company_state_public": company_state_public,
        "sources_checked": sources_checked,
    }


# ---------------------------------------------------------------------------
# Authorised data collection
# ---------------------------------------------------------------------------


def _case_roles(case: Mapping[str, Any], subject: Mapping[str, Any], linked_service_ids: set[str]) -> list[str]:
    subject_set = set(subject["match_variants"]) | set(linked_service_ids)
    roles: list[str] = []

    def hit(value: Any) -> bool:
        return str(value or "").strip().lower() in subject_set

    if hit(case.get("subject_id")):
        roles.append("subject")
    if hit(case.get("client_id")):
        roles.append("client")
    if hit(case.get("fee_payer")) and "client" not in roles:
        roles.append("fee_payer")
    if hit(case.get("service_id")):
        if subject["kind"] == "service" and str(case.get("service_id") or "").strip().lower() == subject["canonical"]:
            roles.append("issuer_service")
        else:
            roles.append("operator_of_issuing_service")
    if hit(case.get("reviewer_service_id")):
        roles.append("reviewer_service")
    terms = case.get("terms") if isinstance(case.get("terms"), Mapping) else {}
    policy = case.get("policy") if isinstance(case.get("policy"), Mapping) else {}
    readers = list(terms.get("authorized_readers") or []) + list(policy.get("authorized_readers") or [])
    if any(str(reader).strip().lower() in subject_set for reader in readers):
        roles.append("authorized_reader")
    return roles


def _case_claim_views(case_view: Mapping[str, Any], as_of_dt: datetime) -> list[dict[str, Any]]:
    claims: list[dict[str, Any]] = []
    for raw in case_view.get("claims") or []:
        if not isinstance(raw, Mapping):
            continue
        issued = views.parse_iso(raw.get("issued_at"))
        if issued is None or issued > as_of_dt:
            continue
        claims.append(_sanitize_claim_view(raw, as_of_dt))
    claims.sort(key=lambda c: (views.parse_iso(c.get("issued_at")) or datetime.min.replace(tzinfo=timezone.utc), int(c.get("version") or 1), str(c.get("claim_id") or "")))
    return claims


def _case_challenge_views(case_view: Mapping[str, Any], as_of_dt: datetime) -> list[dict[str, Any]]:
    challenges: list[dict[str, Any]] = []
    for raw in case_view.get("challenges") or []:
        if not isinstance(raw, Mapping):
            continue
        submitted = views.parse_iso(raw.get("submitted_at"))
        if submitted is None or submitted > as_of_dt:
            continue
        challenges.append(dict(raw))
    challenges.sort(key=lambda c: (views.parse_iso(c.get("submitted_at")) or datetime.min.replace(tzinfo=timezone.utc), str(c.get("challenge_id") or "")))
    return challenges


def _resolve_case_role(case: Mapping[str, Any], subject: Mapping[str, Any], linked_service_ids: set[str]) -> str:
    return ",".join(_case_roles(case, subject, linked_service_ids))


def _collect_authorized(
    svc: AttestationService,
    observer_id: str | None,
    subject: Mapping[str, Any],
    linked_profiles: Sequence[Mapping[str, Any]],
    statuses: Mapping[str, Mapping[str, Any]],
    events_by_sid: Mapping[str, Sequence[Mapping[str, Any]]],
    as_of_dt: datetime,
    as_of_iso: str,
    *,
    linked_service_ids: set[str],
    restrict_case_ids: set[str] | None = None,
    include_contracts: bool = True,
) -> dict[str, Any]:
    observer_vars = _observer_variants(observer_id)
    internal = observer_id is None
    linked_ids = {str(p.get("service_id") or "").strip().lower() for p in linked_profiles}
    subject_variants = set(subject["match_variants"])

    # --- self / operator entitlement ----------------------------------
    if internal:
        is_self_or_operator = True
    elif subject["kind"] == "user":
        is_self_or_operator = bool(observer_vars & views.identity_variants(subject["canonical"]))
    elif subject["kind"] == "service":
        controller = next((str(p.get("controller_id") or "") for p in linked_profiles), "")
        allowed = set(linked_ids) | views.identity_variants(controller) | views.identity_variants(subject["canonical"])
        is_self_or_operator = bool(observer_vars & allowed)
    else:
        is_self_or_operator = bool(observer_vars & views.identity_variants(subject["canonical"]))
    account_view = bool(internal or is_self_or_operator)
    # Bond/reservation visibility is operator-only when the subject actually
    # operates a linked service; a user querying their own client-side history
    # does not thereby become a service operator.
    operator_view = bool(account_view and linked_ids)

    # --- subject account mapping (for flows/direction/readability) ----
    service_accounts = reader.load_service_accounts(linked_ids) if (account_view and linked_ids) else {}
    bond_accounts: set[str] = set()
    subject_accounts: set[str] = set()
    for profile in linked_profiles:
        sid = str(profile.get("service_id") or "").strip().lower()
        bond_acct = str((profile.get("bond") or {}).get("bond_account") or "").strip().lower()
        if bond_acct:
            bond_accounts.add(bond_acct)
        acct_info = service_accounts.get(sid, {})
        if bond_acct:
            subject_accounts.add(bond_acct)
        if acct_info.get("operating_account"):
            subject_accounts.add(str(acct_info["operating_account"]).strip().lower())
        subject_accounts.add(sid)
    if subject["kind"] == "user":
        canonical = subject["canonical"]
        subject_accounts.add(canonical)
        plain = canonical[len("user:") :] if canonical.startswith("user:") else canonical
        if plain:
            subject_accounts.add(f"project:{plain}")
    if internal:
        subject_accounts |= bond_accounts

    def account_readable(account: str) -> bool:
        if internal:
            return True
        if account and account.strip().lower() in subject_accounts and account_view:
            return True
        return bool(account_readable_by(observer_id, account))

    # --- readable certification cases ---------------------------------
    records: list[dict[str, Any]] = []
    readable_cases: list[dict[str, Any]] = []
    guarantee_cases: list[dict[str, Any]] = []
    all_claim_views: dict[str, dict[str, Any]] = {}
    sources_checked: list[str] = []

    if reader.table_exists("attestation_cases"):
        identities = set(subject_variants) | set(linked_ids)
        candidate_ids = reader.load_case_candidates(identities, linked_ids, as_of_iso=as_of_iso)
        if restrict_case_ids is not None:
            candidate_ids = [cid for cid in candidate_ids if cid in restrict_case_ids]
        if candidate_ids:
            sources_checked.append("attestation_cases(observer_entitled)")
            reservations = reader.load_bond_reservations(case_ids=candidate_ids)
            reservations_by_case = {str(r.get("ref_id") or ""): r for r in reservations}
            for case_id in candidate_ids:
                try:
                    case_view = svc.get_case(observer_id, case_id, as_of=as_of_iso)
                except ValueError:
                    continue
                case = dict(case_view)
                created = views.parse_iso(case.get("created_at") or case.get("opened_at"))
                if created is None or created > as_of_dt:
                    continue
                roles = _case_roles(case, subject, linked_ids)
                if not roles:
                    continue
                role_text = ",".join(roles)
                claims = _case_claim_views(case_view, as_of_dt)
                challenges = _case_challenge_views(case_view, as_of_dt)
                try:
                    raw_payments = svc.list_payments(observer_id=observer_id, case_id=case_id)
                except ValueError:
                    raw_payments = []
                payments = [
                    dict(p)
                    for p in raw_payments
                    if isinstance(p, Mapping)
                    and (views.parse_iso(p.get("created_at")) is not None and views.parse_iso(p.get("created_at")) <= as_of_dt)
                ]
                payments.sort(key=lambda p: (views.parse_iso(p.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc), str(p.get("payment_id") or "")))
                reservation = reservations_by_case.get(case_id)
                reservation_state = _reservation_state_as_of(reservation, as_of_dt)
                record_visibility = "INTERNAL" if internal else "OBSERVER_ENTITLED"
                case_rec = views.build_case_record(
                    case,
                    claims=claims,
                    challenges=challenges,
                    payments=payments,
                    reservation_state=reservation_state,
                    as_of_dt=as_of_dt,
                    as_of_iso=as_of_iso,
                    record_visibility=record_visibility,
                    subject_role=role_text,
                    guarantee_visible=True,
                )
                records.append(case_rec)
                readable_cases.append(
                    {
                        "case": case,
                        "roles": roles,
                        "reservation": reservation,
                        "reservation_state": reservation_state,
                        "case_id": case_id,
                    }
                )
                if float(case.get("guarantee_limit") or 0.0) > 0.0 or reservation is not None:
                    guarantee_cases.append(
                        {
                            "case": case,
                            "role": role_text,
                            "reservation": reservation,
                            "case_id": case_id,
                        }
                    )
                # statements + withdrawals
                claim_map = {str(c.get("claim_id")): c for c in claims}
                for claim in claims:
                    cid = str(claim.get("claim_id") or "")
                    prev_id = claim.get("corrects_claim_id") or claim.get("supersedes_claim_id")
                    prev = claim_map.get(str(prev_id)) if prev_id else None
                    if prev is None and prev_id:
                        prev = all_claim_views.get(str(prev_id))
                    all_claim_views[cid] = claim
                    records.append(
                        views.build_statement_record(
                            claim,
                            as_of_iso=as_of_iso,
                            record_visibility=record_visibility,
                            subject_role=role_text,
                            basis_mode="case_authorized" if not internal else "internal",
                            previous_conclusion=prev.get("conclusion") if prev else None,
                            previous_claim_visible=prev is not None,
                            case_subject_is_subject="subject" in roles,
                        )
                    )
                    withdrawn = views.build_withdrawal_record(claim, record_visibility=record_visibility, subject_role=role_text)
                    if withdrawn is not None:
                        records.append(withdrawn)
                # challenge rulings
                if challenges:
                    sources_checked.append("attestation_challenges(observer_entitled)")
                for challenge in challenges:
                    records.append(
                        views.build_challenge_record(
                            challenge,
                            as_of_dt=as_of_dt,
                            record_visibility=record_visibility,
                            subject_role=role_text,
                        )
                    )
                # payment flows (confirmed against ledger entries)
                if payments:
                    payment_event_ids = [str(p.get("event_id") or "") for p in payments]
                    payment_ledger = reader.load_ledger_entries_for_events(payment_event_ids)
                    sources_checked.append("attestation_payments(observer_entitled)")
                    for payment in payments:
                        records.append(
                            summary.build_payment_record(
                                payment,
                                record_visibility=record_visibility,
                                subject_role=role_text,
                                subject_accounts=subject_accounts,
                                bond_accounts=bond_accounts,
                                ledger_entries=payment_ledger,
                            )
                        )
                    # enrich subject_accounts with service accounts observed in visible payments
                    for payment in payments:
                        for key in ("from_account", "to_account"):
                            acc = str(payment.get(key) or "").strip().lower()
                            if acc.startswith(tuple(f"{sid}:" for sid in linked_ids)) and any(tok in acc for tok in ("bond", "operating")):
                                subject_accounts.add(acc)

    # --- operator-visible bond reservation records --------------------
    if operator_view and linked_ids and reader.table_exists("attestation_bond_reservations"):
        reservations = reader.load_bond_reservations(service_ids=linked_ids)
        if reservations:
            sources_checked.append("attestation_bond_reservations(observer_entitled)")
        for row in reservations:
            state = _reservation_state_as_of(row, as_of_dt)
            if state.get("status_as_of") == "NOT_YET_CREATED":
                continue
            created = views.parse_iso(row.get("created_at"))
            if created is None or created > as_of_dt:
                continue
            classification = "bond_reserved" if state["status_as_of"] == "ACTIVE" else (
                "bond_consumed" if state["status_as_of"] == "CONSUMED" else "bond_released"
            )
            sid = str(row.get("service_id") or "")
            subject_is_obligor = sid.strip().lower() in linked_ids
            record = {
                "record_id": f"bond_reservation:{row.get('reservation_id')}",
                "record_type": "bond_reservation",
                "category": "guarantees",
                "classification": classification,
                "occurred_at": views.iso(created),
                "visibility": "INTERNAL" if internal else "OBSERVER_ENTITLED",
                "subject_role": "issuer_service" if subject_is_obligor else "operator_of_service",
                "summary": (
                    f"Bond reservation {row.get('reservation_id')} for case {row.get('ref_id')}: amount {row.get('amount')}, "
                    f"state at cutoff {state['status_as_of']}."
                ),
                "details": {
                    "reservation_id": str(row.get("reservation_id") or ""),
                    "case_id": str(row.get("ref_id") or ""),
                    "service_id": sid,
                    "bond_account": str(row.get("bond_account") or ""),
                    "amount": float(row.get("amount") or 0.0),
                    "state_as_of": state,
                    "subject_is_obligor": bool(subject_is_obligor),
                    "note": "Recorded reservation only; nominal amount is not total exposure and shares the bond account with other cases.",
                },
                "sources": [
                    {"kind": "attestation_bond_reservations", "id": str(row.get("reservation_id") or "")},
                    {"kind": "attestation_cases", "id": str(row.get("ref_id") or "")},
                ],
                "caveats": [
                    "A reservation is not a spent payout; guarantee payouts/fees appear separately as payment records when actually executed.",
                    "The same bond account backs all reservations; nominal amounts are not additive independent coverage.",
                ],
            }
            records.append(record)

    # --- readable contracts -------------------------------------------
    contract_records: list[dict[str, Any]] = []
    if include_contracts and reader.table_exists("contracts"):
        contract_candidates = reader.load_contract_candidates(set(subject_variants) | set(linked_ids))
        for raw in contract_candidates:
            cid = str(raw.get("contract_id") or "")
            created = views.parse_iso(raw.get("created_at"))
            if created is None or created > as_of_dt:
                continue
            subject_set = set(subject_variants) | set(linked_ids)
            roles = contract_views.contract_subject_roles(raw, subject_set)
            if not roles:
                continue
            if not internal:
                try:
                    readable = contract_readable_by(observer_id, cid, row=_contract_row_view(raw))
                except Exception:
                    readable = False
                if not readable:
                    continue
            contract_records.append({"raw": raw, "roles": roles, "contract_id": cid})
        if contract_records:
            sources_checked.append("contracts(observer_entitled)")
            cids = [item["contract_id"] for item in contract_records]
            all_events = reader.load_contract_events(cids)
            all_proposals = reader.load_contract_proposals(cids)
            replays: dict[str, dict[str, Any]] = {}
            all_sids: list[str] = []
            for item in contract_records:
                cid = item["contract_id"]
                replay = contract_views.replay_contract_status(
                    item["raw"], all_events.get(cid, []), all_proposals.get(cid, []), as_of=as_of_dt
                )
                replays[cid] = replay
                all_sids.extend(replay.get("settlement_event_ids") or [])
            ledger_entries = reader.load_ledger_entries_for_events(all_sids) if all_sids else []
            if ledger_entries:
                sources_checked.append("ledger_entries(observer_entitled)")
                sources_checked.append("contract_events(observer_entitled)")
            ledger_event_times = reader.load_event_times_for_ledger_ids(all_sids) if all_sids else {}
            for item in contract_records:
                cid = item["contract_id"]
                replay = replays[cid]
                default_event = (replay.get("default_events") or [None])[-1]
                cause: dict[str, Any] | None = None
                if str(replay.get("status_as_of") or "").upper() == "DEFAULTED":
                    evidence = contract_views.default_cause_evidence(replay, as_of=as_of_dt)
                    cause = contract_views.classify_default_cause(evidence, account_readable=account_readable)
                bindings = extract_contract_bindings(item["raw"].get("terms") or {})
                record = contract_views.build_contract_record(
                    contract=item["raw"],
                    replay=replay,
                    cause=cause,
                    ledger_entries=ledger_entries,
                    ledger_event_times=ledger_event_times,
                    subject_accounts=subject_accounts,
                    account_readable=account_readable,
                    subject_roles=item["roles"],
                    attestation_bindings=bindings,
                    visibility="INTERNAL" if internal else "OBSERVER_ENTITLED",
                    as_of=as_of_dt,
                )
                records.append(record)

    # --- public guarantees metadata from linked services --------------
    bond_capacity = (
        _bond_capacity_as_of(
            linked_profiles, service_accounts, as_of_dt, as_of_iso, case_ids=restrict_case_ids
        )
        if operator_view
        else []
    )

    has_entitlement = bool(internal or is_self_or_operator or readable_cases or contract_records or (operator_view and linked_ids))
    return {
        "records": records,
        "readable_cases": readable_cases,
        "guarantee_cases": guarantee_cases,
        "is_self_or_operator": is_self_or_operator,
        "operator_view": operator_view,
        "has_entitlement": has_entitlement,
        "sources_checked": sources_checked,
        "bond_capacity": bond_capacity,
        "contract_count": len(contract_records),
        "service_accounts": service_accounts,
        "subject_accounts": subject_accounts,
        "bond_accounts": bond_accounts,
    }
