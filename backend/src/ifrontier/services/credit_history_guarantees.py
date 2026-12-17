"""Guarantee registration / authorised disclosure / broadcast layering (P5).

Pure read-model assembly over recorded bond reservations, case guarantees and
service bond accounts.  No writes, no adapter calls, no credit score.  Shared
bond-account capacity and as-of cash are reconstructed from real reservation
rows and ledger entries linked to stored events; unlinked ledger entries make
the as-of balance explicitly unknown rather than guessed.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence

from ifrontier.infra.sqlite import credit_history_read as reader
from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.services import credit_history_views as views
from ifrontier.services.credit_history_core import _reservation_state_as_of

# ---------------------------------------------------------------------------
# Guarantee layer
# ---------------------------------------------------------------------------


def _bond_capacity_as_of(
    linked_profiles: Sequence[Mapping[str, Any]],
    service_accounts: Mapping[str, Mapping[str, str]],
    as_of_dt: datetime,
    as_of_iso: str,
    *,
    case_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for profile in linked_profiles:
        sid = str(profile.get("service_id") or "")
        sid_low = sid.lower()
        acct_info = service_accounts.get(sid_low, {})
        bond_account = str(acct_info.get("bond_account") or (profile.get("bond") or {}).get("bond_account") or "")
        current_cash: float | None
        try:
            current_cash = float(get_snapshot(bond_account).cash) if bond_account else None
        except Exception:
            current_cash = None
        ledger = reader.load_ledger_entries_for_accounts([bond_account]) if bond_account else []
        event_ids = [str(entry.get("event_id") or "") for entry in ledger]
        payment_times = reader.load_attestation_payment_times(event_ids)
        event_times = reader.load_event_times_for_ledger_ids(event_ids)
        times: dict[str, str] = {}
        for eid in event_ids:
            if not eid:
                continue
            t = payment_times.get(eid) or event_times.get(eid)
            if t:
                times[eid] = t
        unlinked = [entry for entry in ledger if str(entry.get("event_id") or "") not in times]
        cash_as_of: float | None
        basis: str
        if current_cash is None:
            cash_as_of, basis = None, "bond_account_not_readable"
        elif not ledger:
            cash_as_of, basis = round(current_cash, 6), "no_linked_ledger_entries"
        elif unlinked:
            cash_as_of, basis = None, "unknown_unlinked_ledger_entries"
        else:
            post_delta = 0.0
            for entry in ledger:
                occurred = views.parse_iso(times.get(str(entry.get("event_id") or "")))
                if occurred is not None and occurred > as_of_dt:
                    post_delta += float(entry.get("delta") or 0.0)
            cash_as_of = round(current_cash - post_delta, 6)
            basis = "current_cash_minus_linked_entries_after_as_of"

        reservations = reader.load_bond_reservations(service_ids=[sid])
        if case_ids is not None:
            reservations = [
                row for row in reservations if str(row.get("ref_id") or "") in case_ids
            ]
        active_reserved = 0.0
        reservation_views: list[dict[str, Any]] = []
        for row in reservations:
            state = _reservation_state_as_of(row, as_of_dt)
            if state.get("status_as_of") == "NOT_YET_CREATED":
                continue
            reservation_views.append(
                {
                    "reservation_id": str(row.get("reservation_id") or ""),
                    "case_id": str(row.get("ref_id") or ""),
                    "amount": float(row.get("amount") or 0.0),
                    "state": state,
                }
            )
            if state.get("status_as_of") == "ACTIVE":
                active_reserved += float(state.get("reserved_as_of") or 0.0)
        active_reserved = round(active_reserved, 6)
        available = round(max(0.0, cash_as_of - active_reserved), 6) if cash_as_of is not None else None
        out.append(
            {
                "service_id": sid,
                "bond_account": bond_account or None,
                "bonded_cash_as_of": cash_as_of,
                "active_reserved_as_of": active_reserved,
                "available_as_of": available,
                "cash_basis": basis,
                "active_reservation_count": sum(
                    1 for item in reservation_views if item["state"].get("status_as_of") == "ACTIVE"
                ),
                "reservations_as_of": reservation_views,
                "shared_across_cases": True,
                "independent_full_coverage_for_each_case": False,
                "reservation_filter": "selected_cases_only" if case_ids is not None else "all_service_reservations",
                "as_of": as_of_iso,
                "caveats": [
                    "All case guarantees for this service are reservations on the same bond account; nominal limits are not additive independent coverage.",
                    "If several covered outcomes occur, the bond account can pay only up to its available balance; any excess is unfunded/unknown.",
                    "The bond balance/capacity shown is reconstructed as of the requested cutoff and excludes off-registry obligations and free-form DSL contracts.",
                ]
                + (
                    [
                        "Reservation figures cover only the selected cases; other reservations on this bond account are outside this selection and are not included.",
                    ]
                    if case_ids is not None
                    else []
                ),
            }
        )
    return out


def _case_guarantee_item(
    *,
    case: Mapping[str, Any],
    role: str,
    reservation: Mapping[str, Any] | None,
    as_of_dt: datetime,
    subject: Mapping[str, Any],
    linked_service_ids: set[str],
    operator_view: bool,
) -> dict[str, Any]:
    service_id = str(case.get("service_id") or "")
    subject_is_obligor = service_id.strip().lower() in linked_service_ids
    state = _reservation_state_as_of(reservation, as_of_dt)
    item: dict[str, Any] = {
        "case_id": str(case.get("case_id") or ""),
        "obligor_service_id": service_id,
        "subject_role_in_case": role,
        "subject_is_obligor": bool(subject_is_obligor),
        "obligee_role": "client/beneficiary" if role in {"client", "subject"} else "other_party",
        "guarantee_limit": float(case.get("guarantee_limit") or 0.0),
        "reservation": state,
        "bond_account": None,
        "shared_bond_disclosure": "operator_only",
        "source": {"kind": "attestation_cases", "id": str(case.get("case_id") or "")},
        "note": (
            "This is a nominal guarantee limit for one recorded case, not the subject's total exposure."
            if subject_is_obligor
            else "This is a guarantee benefitting the client/beneficiary of this case, not a guarantee issued by the subject."
        ),
    }
    if operator_view and subject_is_obligor:
        item["shared_bond_disclosure"] = "see_shared_bond_account"
        item["shared_bond_note"] = "All case guarantees of this service share one bond account and are not independently fully covered."
    return item


def _build_guarantees(
    *,
    subject: Mapping[str, Any],
    linked_profiles: Sequence[Mapping[str, Any]],
    statuses: Mapping[str, Mapping[str, Any]],
    guarantee_cases: Sequence[Mapping[str, Any]],
    operator_view: bool,
    bond_capacity: Sequence[Mapping[str, Any]],
    public_only: bool,
    visible_contract_count: int,
    as_of_iso: str,
    selection_note: str | None = None,
) -> dict[str, Any]:
    declared: list[dict[str, Any]] = []
    for profile in linked_profiles:
        sid = str(profile.get("service_id") or "")
        state = statuses.get(sid.lower(), {})
        known = bool(state.get("declared_limit_as_of_known", True))
        declared.append(
            {
                "service_id": sid,
                "display_name": profile.get("display_name"),
                "liability_limit": float(profile.get("liability_limit") or 0.0) if known else None,
                "status": "declared_at_as_of" if known else "unknown_changed_after_as_of",
                "source": "attestation_services.liability_limit",
                "caveat": "Declared liability cap only; it is not a guarantee of payment, not a case-level guarantee disclosure, and not total exposure.",
            }
        )

    items: list[dict[str, Any]] = []
    if not public_only:
        for case in guarantee_cases:
            if float(case.get("guarantee_limit") or 0.0) <= 0.0 and not case.get("reservation"):
                continue
            items.append(
                _case_guarantee_item(
                    case=case["case"],
                    role=str(case.get("role") or ""),
                    reservation=case.get("reservation"),
                    as_of_dt=views.parse_iso(as_of_iso),
                    subject=subject,
                    linked_service_ids={str(p.get("service_id") or "").lower() for p in linked_profiles},
                    operator_view=operator_view,
                )
            )
    nominal_sum = round(sum(float(item.get("guarantee_limit") or 0.0) for item in items), 6)

    if public_only:
        shared_bond = {
            "status": "not_disclosed_to_observer",
            "note": "Bond account balances, aggregate reservations and case-level guarantees are not public; public scope only exposes declared liability_limit metadata.",
        }
        other_contracts = {
            "status": "unknown",
            "visible_contract_count": "not_visible_in_public_scope",
            "note": "Contracts are private to their parties; free-form DSL terms may replicate guarantee effects and are not counted as registered guarantees.",
        }
    elif operator_view:
        shared_bond = {
            "status": "visible_to_operator",
            "bond_accounts_as_of": [dict(item) for item in bond_capacity],
            "shared_across_cases": True,
            "independent_full_coverage_for_each_case": False,
            "note": "Every listed case guarantee is a reservation against the same service bond account; the nominal limits are not additive independent guarantees, and available balance can be less than the sum of nominal limits.",
        }
        other_contracts = {
            "status": "unknown",
            "visible_contract_count": int(visible_contract_count),
            "note": "Free-form DSL contracts may replicate guarantee or liability effects; their economic substance is not classified and they are not added to registered guarantee figures.",
        }
    else:
        shared_bond = {
            "status": "not_disclosed_to_observer",
            "note": "Bond account balance, aggregate reservations and other cases' guarantees are visible only to the service operator/controller or trusted internal reads. Same-bond sharing is still a caveat and cannot be ruled out.",
        }
        other_contracts = {
            "status": "unknown",
            "visible_contract_count": int(visible_contract_count),
            "note": "Free-form DSL contracts may replicate guarantee or liability effects; their economic substance is not classified.",
        }

    return {
        "layers": {
            "registered": {
                "role": "actual recorded bond reservations / case guarantee commitments",
                "status": (
                    "not_visible_to_observer"
                    if public_only
                    else ("included" if items or operator_view else "none_visible_for_subject")
                ),
                "items": [] if public_only else items,
                "nominal_limit_sum_included_items": None if public_only else nominal_sum,
                "note": (
                    "Public scope does not show registered case guarantees or bond reservations; their existence/count is not revealed."
                    if public_only
                    else "Registered reservations only; the included nominal sum is limited to the cases in this view and is not total exposure."
                ),
            },
            "authorized_disclosure": {
                "role": "observer-scoped read of registered guarantee records",
                "status": (
                    "not_available_to_observer"
                    if public_only
                    else ("included_in_observer_scoped_view" if items or operator_view else "none_visible_for_subject")
                ),
                "items": [] if public_only else items,
                "scope_note": (
                    "Authorized disclosure here means this observer is entitled to read these records; it is not a public disclosure or broadcast."
                    + (f" {selection_note}" if selection_note else "")
                ),
            },
            "public_disclosure": {
                "role": "disclosure to the general public",
                "status": "not_publicly_disclosed",
                "items": [],
                "note": "No public primitive discloses case-level guarantees or live bond capacity; declared liability_limit metadata is registration information, not a public guarantee disclosure.",
            },
            "broadcast": {
                "role": "news/WS broadcast",
                "status": "no_broadcast_record",
                "items": [],
                "note": "No news/WS broadcast of guarantees or bond balances is recorded; explicit public statement disclosure is a separate statement layer, not a guarantee broadcast.",
            },
        },
        "declared_liability_limit": declared,
        "shared_bond_account": shared_bond,
        "total_exposure": {
            "status": "unknown",
            "registered_nominal_limits_are_not_total_exposure": True,
            "reason": "Registered guarantee/liability figures cover only recorded attestation cases; free-form DSL contracts, off-registry promises, future obligations and duplicate/independent liabilities cannot be bounded by this read model.",
            "note": "Do not read a registered nominal amount or declared liability limit as the subject's whole risk or whole economic exposure; it is not the subject's whole risk.",
        },
        "other_contract_exposure": other_contracts,
        "caveats": [
            "Guarantee/registration, observer-authorised disclosure and broadcast are separate layers; a private guarantee is not automatically public and no broadcast is inferred.",
            "Reservations share the bond account; the same bond cannot be counted as full independent coverage for several businesses at once.",
            "Free-form DSL contracts may reproduce guarantee economics; where economic substance cannot be determined it stays unknown and is not added to registered guarantees.",
            "A registered/declared amount is not total exposure, not the subject's whole risk and not the subject's whole economic exposure.",
        ],
    }
