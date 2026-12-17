"""P5 guarantee registration / authorised disclosure / broadcast separation.

Covers shared bond accounts, limited-scope authorised guarantee summaries,
as-of bond-capacity reconstruction from real ledger/payout records, and generic
denials for missing/unauthorised/future/unrelated targets.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from attestation_fixture import (  # noqa: E402
    T0,
    T1,
    T1_30,
    T2,
    T3,
    env,
)

from credit_history_fixture import (  # noqa: E402
    T1_15,
    T1_31,
    T1_32,
    T2_30,
    T6,
    assert_no_scoring,
    blob,
    cash,
    challenge_policy,
    guarantee_disclosure,
    independent_review,
    open_exception_case,
    open_no_objection_case,
    query,
    records_of,
    submit_challenge,
)
from ifrontier.services.credit_history import (  # noqa: E402
    GENERIC_NOT_FOUND,
    CreditHistoryNotFoundError,
    CreditHistoryValidationError,
)


T1_45 = "2026-12-17T10:45:00+00:00"


# ---------------------------------------------------------------------------
# 1. Layers, shared bond, public metadata vs private guarantees, as-of
# ---------------------------------------------------------------------------


def test_guarantee_layers_shared_bond_and_limited_scope_disclosure(env):
    env.new_room()
    svc = env.service()
    env.set_time(T1)
    env.fund("registry:default:bond", 15_000.0)
    # Declared liability cap is registration metadata (public profile), not a
    # case-level guarantee disclosure.
    svc.update_service(
        service_id="registry:default",
        operator_id="registry:default",
        liability_limit=12_000.0,
        pricing={"one_time_fee": 0.0},
        now=T1,
    )
    case1 = open_no_objection_case(
        env, svc, request_key="g-case-1", guarantee_limit=10_000.0, open_at=T1
    )
    case2 = open_no_objection_case(
        env, svc, request_key="g-case-2", guarantee_limit=5_000.0, open_at=T1_30
    )
    assert cash("registry:default:bond") == 15_000.0  # pledged, not spent

    # ---- public view: no private guarantees, no bond balance, no counts ----
    public = query("public", "registry:default", as_of=T1_45, limit=500)
    assert public["coverage"]["visible_record_count"] == 0
    layers = public["guarantees"]["layers"]
    assert layers["registered"]["status"] == "not_visible_to_observer" and layers["registered"]["items"] == []
    assert layers["authorized_disclosure"]["status"] == "not_available_to_observer"
    assert layers["public_disclosure"]["status"] == "not_publicly_disclosed"
    assert layers["broadcast"]["status"] == "no_broadcast_record"
    assert public["guarantees"]["shared_bond_account"]["status"] == "not_disclosed_to_observer"
    assert public["guarantees"]["total_exposure"]["status"] == "unknown"
    pub_blob = blob(public)
    for secret in (case1, case2, "registry:default:bond", "15000", "10000", "5000"):
        assert secret not in pub_blob
    # Declared liability_limit is public registration metadata, with a caveat.
    declared = public["guarantees"]["declared_liability_limit"]
    assert len(declared) == 1 and declared[0]["liability_limit"] == 12_000.0
    assert declared[0]["status"] == "declared_at_as_of"
    assert "not total exposure" in declared[0]["caveat"]
    assert_no_scoring(public)

    # ---- operator view: registered + authorised disclosure, shared bond ----
    operator = query("registry:default", "registry:default", as_of=T1_45, limit=500)
    assert operator["subject"]["kind"] == "service"
    assert operator["view"]["access_basis"] == "self_or_operator"
    layers = operator["guarantees"]["layers"]
    assert layers["registered"]["status"] == "included"
    assert layers["authorized_disclosure"]["status"] == "included_in_observer_scoped_view"
    assert layers["public_disclosure"]["status"] == "not_publicly_disclosed"
    assert layers["broadcast"]["status"] == "no_broadcast_record"
    items = layers["registered"]["items"]
    assert {item["case_id"] for item in items} == {case1, case2}
    assert all(item["subject_is_obligor"] is True for item in items)
    assert all(item["reservation"]["status_as_of"] == "ACTIVE" for item in items)
    assert layers["registered"]["nominal_limit_sum_included_items"] == 15_000.0
    shared = operator["guarantees"]["shared_bond_account"]
    assert shared["status"] == "visible_to_operator"
    assert shared["shared_across_cases"] is True
    assert shared["independent_full_coverage_for_each_case"] is False
    acct = shared["bond_accounts_as_of"][0]
    assert acct["bond_account"] == "registry:default:bond"
    assert acct["bonded_cash_as_of"] == 15_000.0
    assert acct["active_reserved_as_of"] == 15_000.0
    assert acct["available_as_of"] == 0.0
    assert acct["active_reservation_count"] == 2
    assert acct["independent_full_coverage_for_each_case"] is False
    assert {item["case_id"] for item in acct["reservations_as_of"]} == {case1, case2}
    assert any("not additive independent coverage" in c for c in acct["caveats"])
    assert any("not total exposure" in c.lower() for c in operator["guarantees"]["caveats"])
    # Reservation records are separate records; cases carry their own guarantee.
    reservations = records_of(operator, classification="bond_reserved", category="guarantees")
    assert {r["details"]["case_id"] for r in reservations} == {case1, case2}
    assert all(r["subject_role"] == "issuer_service" for r in reservations)
    op_cases = records_of(operator, record_type="certification_case")
    assert {r["details"]["case_id"] for r in op_cases} == {case1, case2}
    assert all(r["details"]["case_guarantee"]["guarantee_limit"] > 0 for r in op_cases)
    assert operator["guarantees"]["other_contract_exposure"]["status"] == "unknown"
    assert operator["guarantees"]["total_exposure"]["registered_nominal_limits_are_not_total_exposure"] is True
    assert_no_scoring(operator)

    # ---- as_of before case2 opened: only case1's guarantee exists ----
    early = query("registry:default", "registry:default", as_of=T1_15, limit=500)
    assert {item["case_id"] for item in early["guarantees"]["layers"]["registered"]["items"]} == {case1}
    early_acct = early["guarantees"]["shared_bond_account"]["bond_accounts_as_of"][0]
    assert early_acct["active_reserved_as_of"] == 10_000.0
    assert early_acct["available_as_of"] == 5_000.0
    assert early_acct["active_reservation_count"] == 1
    assert case2 not in blob(early)

    # ---- client (case reader, beneficiary, not operator): case guarantees
    # visible for their own cases, but bond capacity and other-case info hidden ----
    client = query("user:client", "user:client", as_of=T1_45, limit=500)
    client_layers = client["guarantees"]["layers"]
    assert client_layers["registered"]["status"] == "included"
    client_items = client_layers["registered"]["items"]
    assert {item["case_id"] for item in client_items} == {case1, case2}
    assert all(item["subject_is_obligor"] is False for item in client_items)
    assert all(item["obligor_service_id"] == "registry:default" for item in client_items)
    assert all(item["obligee_role"] == "client/beneficiary" for item in client_items)
    assert "this is a guarantee benefitting" in client_items[0]["note"].lower()
    assert client["guarantees"]["shared_bond_account"]["status"] == "not_disclosed_to_observer"
    assert "registry:default:bond" not in blob(client)
    assert "bonded_cash_as_of" not in blob(client)
    client_reservations = records_of(client, category="guarantees")
    assert client_reservations == []  # raw reservation rows are operator-only
    assert_no_scoring(client)

    # ---- explicit, limited-scope authorised disclosure ----
    limited = guarantee_disclosure("user:client", "user:client", case_ids=[case1], as_of=T1_45)
    assert limited["selection"]["mode"] == "EXPLICIT_CASE_IDS"
    assert limited["selection"]["included_case_ids"] == [case1]
    assert limited["guarantees"]["layers"]["registered"]["items"][0]["case_id"] == case1
    assert case2 not in blob(limited)
    assert limited["guarantees"]["shared_bond_account"]["status"] == "not_disclosed_to_observer"
    assert "other cases" in limited["selection"]["scope_note"]

    limited_op = guarantee_disclosure("registry:default", "registry:default", case_ids=[case1], as_of=T1_45)
    assert limited_op["selection"]["included_case_ids"] == [case1]
    assert case2 not in blob(limited_op)
    lp_shared = limited_op["guarantees"]["shared_bond_account"]
    assert lp_shared["status"] == "visible_to_operator"
    lp_acct = lp_shared["bond_accounts_as_of"][0]
    # The limited selection only sums/retains the selected case's reservation,
    # and notes that other reservations outside the selection are not included.
    assert lp_acct["active_reserved_as_of"] == 10_000.0
    assert lp_acct["available_as_of"] == 5_000.0
    assert lp_acct["active_reservation_count"] == 1
    assert lp_acct["reservation_filter"] == "selected_cases_only"
    assert any("outside this selection" in c for c in lp_acct["caveats"])


# ---------------------------------------------------------------------------
# 2. as_of bond capacity after an actual guarantee payout; no future leak
# ---------------------------------------------------------------------------


def test_guarantee_as_of_bond_capacity_and_payout_are_reconstructed(env):
    env.new_room()
    svc = env.service()
    env.set_time(T1)
    env.fund("registry:default:bond", 20_000.0)
    case_id, claim_id, _ = open_exception_case(
        env, svc, request_key="payout-1", open_at=T1, tick_at=None,
        request_overrides={
            "guarantee_limit": 5000.0,
            "challenge_deposit": 200.0,
            "challenge_policy": challenge_policy(),
            "review_policy": independent_review(),
        },
    )
    rep = svc.tick(now=T1_30)
    claim_id = next(item["claim_id"] for item in rep["exception_reports"] if item["case_id"] == case_id)
    ch = submit_challenge(svc, case_id=case_id, claim_id=claim_id, request_key="payout-ch", signals=("compliant",), now=T1_31)
    # Before the review at 10:32, the 10:31 view must show bond 20000 and
    # reservation active (5000), with no payout yet.
    before_review = query("registry:default", "registry:default", as_of=T1_31, limit=500)
    acct_before = before_review["guarantees"]["shared_bond_account"]["bond_accounts_as_of"][0]
    assert acct_before["bonded_cash_as_of"] == 20_000.0
    assert acct_before["active_reserved_as_of"] == 5_000.0
    assert acct_before["available_as_of"] == 15_000.0
    assert acct_before["active_reservation_count"] == 1
    res_before = records_of(before_review, classification="bond_reserved", category="guarantees")
    assert len(res_before) == 1 and res_before[0]["details"]["state_as_of"]["status_as_of"] == "ACTIVE"
    assert not records_of(before_review, classification="bond_consumed")
    assert not records_of(before_review, classification="guarantee_payout")
    before_case = records_of(before_review, record_type="certification_case")[0]
    assert before_case["details"]["case_guarantee"]["reservation"]["status_as_of"] == "ACTIVE"
    assert before_case["details"]["case_guarantee"]["reservation"]["reserved_as_of"] == 5000.0

    # Review at 10:32: OVERTURNED pays 1000 from the bond; reservation consumed.
    reviewed = svc.review_challenge(ch["challenge_id"], now=T1_32)
    assert reviewed["ruling"] == "OVERTURNED"
    assert cash("registry:default:bond") == 19_000.0
    assert cash("user:subject") == 100_000.0 - 200.0 + 1000.0 + 200.0  # challenger deposit + payout + refund

    after = query("registry:default", "registry:default", as_of=T3, limit=500, attestation=svc)
    acct_after = after["guarantees"]["shared_bond_account"]["bond_accounts_as_of"][0]
    assert acct_after["bonded_cash_as_of"] == 19_000.0
    assert acct_after["active_reserved_as_of"] == 0.0
    assert acct_after["available_as_of"] == 19_000.0
    assert acct_after["active_reservation_count"] == 0
    consumed = records_of(after, classification="bond_consumed", category="guarantees")[0]
    assert consumed["details"]["state_as_of"]["consumed_as_of"] == 1000.0
    assert consumed["details"]["state_as_of"]["released_as_of"] == 4000.0
    assert consumed["details"]["state_as_of"]["closed_at_as_of"] == T1_32
    payouts = records_of(after, classification="guarantee_payout")
    assert len(payouts) == 1
    payout = payouts[0]
    assert payout["details"]["amount"] == 1000.0
    assert payout["details"]["subject_direction"] == "outflow_from_subject"
    assert payout["details"]["bond_related"] is True
    assert payout["details"]["ledger_confirmed"] is True
    assert payout["details"]["ledger_entry_count"] >= 2
    after_case = records_of(after, record_type="certification_case")[0]
    assert after_case["details"]["case_guarantee"]["reservation"]["status_as_of"] == "CONSUMED"
    assert after_case["details"]["case_guarantee"]["reservation"]["consumed_as_of"] == 1000.0

    # The same 10:31 cutoff still reconstructs the pre-payout capacity even
    # though the live bond balance is now 19000 (no future leak).
    again_before = query("registry:default", "registry:default", as_of=T1_31, limit=500)
    assert again_before["guarantees"]["shared_bond_account"]["bond_accounts_as_of"][0]["bonded_cash_as_of"] == 20_000.0
    assert not records_of(again_before, classification="guarantee_payout")

    # Public / unauthorised views still contain no guarantee records or payout.
    pub = query("public", "registry:default", as_of=T3, limit=500)
    assert pub["coverage"]["visible_record_count"] == 0
    assert case_id not in blob(pub) and "1000" not in blob(pub) and "registry:default:bond" not in blob(pub)
    assert pub["guarantees"]["layers"]["registered"]["items"] == []
    assert_no_scoring(after)


# ---------------------------------------------------------------------------
# 3. Generic denials for guarantee selection; public layer without selection
# ---------------------------------------------------------------------------


def test_guarantee_case_selection_generic_denials_and_public_layer(env):
    env.new_room()
    svc = env.service()
    env.set_time(T1)
    env.fund("registry:default:bond", 10_000.0)
    case_id = open_no_objection_case(
        env, svc, request_key="g-deny-1", guarantee_limit=5_000.0, open_at=T1
    )
    allowed_operator = guarantee_disclosure("registry:default", "registry:default", case_ids=[case_id], as_of=T1_30)
    assert allowed_operator["selection"]["included_case_ids"] == [case_id]

    denied_calls = [
        # unauthorised observer explicitly selecting the case
        ("user:mallory", "registry:default", [case_id]),
        # public observer explicitly selecting the case
        ("public", "registry:default", [case_id]),
        # unauthenticated / unrelated observer
        ("user:other_client", "registry:default", [case_id]),
        # missing case id (must be indistinguishable from unauthorised)
        ("user:mallory", "registry:default", ["missing-case-id"]),
        # future case for the operator (created after the requested cutoff)
        ("registry:default", "registry:default", [case_id]),
        # unrelated subject identity
        ("registry:default", "user:ghost-subject", [case_id]),
        # nonexistent observer identity for an existing case
        ("user:ghost-observer", "registry:default", [case_id]),
    ]
    messages: list[str] = []
    for observer, subject, case_ids in denied_calls:
        as_of = T0 if observer == "registry:default" and subject == "registry:default" else T1_30
        with pytest.raises(CreditHistoryNotFoundError) as exc:
            guarantee_disclosure(observer, subject, case_ids=case_ids, as_of=as_of)
        messages.append(str(exc.value))
        assert case_id not in str(exc.value) and "missing-case-id" not in str(exc.value)
    assert set(messages) == {GENERIC_NOT_FOUND}

    with pytest.raises(CreditHistoryValidationError):
        guarantee_disclosure("registry:default", "registry:default", case_ids=[], as_of=T1_30)

    # Omitting case_ids is a public-layer read for public/unauthorised callers:
    # no error, no existence leak, no private guarantee data.
    pub = guarantee_disclosure("public", "registry:default", as_of=T1_30)
    assert pub["selection"]["mode"] == "PUBLIC_ONLY"
    assert pub["selection"]["included_case_ids"] == []
    assert pub["view"]["scope"] == "PUBLIC" and pub["view"]["public_only"] is True
    assert pub["guarantees"]["layers"]["registered"]["status"] == "not_visible_to_observer"
    for secret in (case_id, "registry:default:bond", "5000", "10000"):
        assert secret not in blob(pub)
    unauth = guarantee_disclosure("user:mallory", "registry:default", as_of=T1_30)
    assert unauth["selection"]["mode"] == "PUBLIC_ONLY"
    assert unauth["view"]["public_only"] is True

    # Client (case reader) may read a limited guarantee summary of their own case.
    client = guarantee_disclosure("user:client", "user:client", case_ids=[case_id], as_of=T1_30)
    assert client["selection"]["included_case_ids"] == [case_id]
    item = client["guarantees"]["layers"]["registered"]["items"][0]
    assert item["subject_is_obligor"] is False and item["guarantee_limit"] == 5000.0
    assert "registry:default:bond" not in blob(client)

    # An unknown subject with no explicit selection is an empty public view, not
    # an error and not an existence oracle.
    ghost = guarantee_disclosure("public", "user:ghost-subject", as_of=T1_30)
    assert ghost["selection"]["mode"] == "PUBLIC_ONLY"
    assert ghost["guarantees"]["layers"]["registered"]["items"] == []
    assert_no_scoring(pub)
