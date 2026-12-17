"""P5 evidence-based credit history: coverage, as-of, disclosure and contracts.

Real isolated SQLite rooms; no online model/network.  Each test drives real
attestation/contract/company services so the read model sees genuine statements,
events, payments, ledger entries and disclosures.
"""

from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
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
    T2_5,
    T2_6,
    T2_10,
    T3,
    T4,
    T5,
    SpyAdapter,
    base_request,
    env,
    open_case,
)

from credit_history_fixture import (  # noqa: E402
    T1_15,
    T1_31,
    T1_32,
    T2_2,
    T2_3,
    T2_30,
    T6,
    assert_no_scoring,
    blob,
    cash,
    cash_transfers,
    challenge_policy,
    create_active_contract,
    db_fingerprint,
    equity_transfers,
    guarantee_disclosure,
    independent_review,
    ledger_rows,
    normalise_result,
    open_exception_case,
    open_no_objection_case,
    open_periodic_case,
    query,
    records_of,
    seed_company,
    submit_challenge,
)
from ifrontier.infra.sqlite.db import close_connection, room_id_var  # noqa: E402
from ifrontier.services import credit_history as credit  # noqa: E402
from ifrontier.services.credit_history import (  # noqa: E402
    CreditHistoryNotFoundError,
    CreditHistoryValidationError,
)


# ---------------------------------------------------------------------------
# 1. No history / no entitlement is not "no risk"; public == unauthorised
# ---------------------------------------------------------------------------


def test_public_no_records_is_not_no_risk_and_unauthorised_matches_public(env):
    env.new_room()
    svc = env.service()
    env.set_time(T1)
    case_id, claim_id, _ = open_exception_case(env, svc, request_key="priv-1")
    # A pending NO_OBJECTION engagement: not-yet-due at 10:15, no finding.
    pending_case_id = open_no_objection_case(
        env, svc, request_key="pending-1", guarantee_limit=0.0, open_at=T1
    )

    public = query("public", "user:subject", as_of=T3)
    unauthorised = query("user:mallory", "user:subject", as_of=T3)
    forced_public = query("user:subject", "user:subject", as_of=T3, scope="PUBLIC")
    self_view = query("user:subject", "user:subject", as_of=T3, limit=500)
    operator = query("registry:default", "user:subject", as_of=T3, limit=500)

    assert public == unauthorised == forced_public
    assert public["view"]["scope"] == "PUBLIC" and public["view"]["access_basis"] == "public_only"
    assert public["coverage"]["public_only"] is True
    assert public["coverage"]["visible_record_count"] == 0
    assert public["records"] == []
    assert public["coverage"]["complete"] is False
    assert "not evidence of no risk" in " ".join(public["caveats"])
    assert "hidden_record" not in blob(public).lower()  # no hidden-count side channel
    assert case_id not in blob(public) and claim_id not in blob(public)
    assert "support-breach" not in blob(public)
    assert public["guarantees"]["layers"]["registered"]["status"] == "not_visible_to_observer"
    assert public["guarantees"]["layers"]["broadcast"]["status"] == "no_broadcast_record"

    # The subject and the issuing agency see the private case and statement.
    assert self_view["view"]["scope"] == "OBSERVER_ENTITLED"
    assert self_view["view"]["access_basis"] == "self_or_operator"
    assert self_view["coverage"]["visible_record_count"] >= 3
    assert records_of(self_view, classification="statement_found_in_scope")
    assert records_of(self_view, classification="completed_certification")
    assert case_id in blob(self_view) and claim_id in blob(self_view)

    # The agency is a case reader (not the subject), so it is observer-entitled
    # through case/party access, not via a fabricated "self" claim.
    assert operator["view"]["access_basis"] == "party_entitlement"
    assert operator["coverage"]["visible_record_count"] == self_view["coverage"]["visible_record_count"]

    # At 10:15 the public record is still empty; the subject sees both
    # engagements, with the no-objection one explicitly not yet due and no
    # statement issued yet.  Future findings/claims are invisible.
    early = query("user:subject", "user:subject", as_of=T1_15, limit=500)
    early_cases = {r["details"]["case_id"]: r for r in records_of(early, record_type="certification_case")}
    assert set(early_cases) == {case_id, pending_case_id}
    assert early_cases[pending_case_id]["classification"] == "not_yet_due_certification"
    assert early_cases[pending_case_id]["details"]["status_as_of"] == "OPEN"
    assert early_cases[case_id]["classification"] == "in_progress_certification"
    assert not records_of(early, category="statements")
    assert query("public", "user:subject", as_of=T1_15, limit=500)["coverage"]["visible_record_count"] == 0

    # A well-formed but unknown subject returns an empty public view, not an
    # existence oracle or a different error.
    ghost = query("public", "user:ghost-subject", as_of=T3)
    assert ghost["coverage"]["visible_record_count"] == 0
    assert set(ghost.keys()) == set(public.keys())
    assert ghost["records"] == [] and ghost["view"]["scope"] == "PUBLIC"
    assert_no_scoring(public)
    assert_no_scoring(self_view)


# ---------------------------------------------------------------------------
# 2. Public disclosed history vs fully authorised history; two worlds
# ---------------------------------------------------------------------------


def _selective_world(env, *, extra_private: bool):
    room = env.new_room()
    svc = env.service()
    env.set_time(T1)
    # Public statement: NOT_FOUND within scope, explicitly disclosed by client.
    case_public, claim_public, _ = open_exception_case(
        env, svc, request_key="sel-public", signals=("compliant",), tick_at=None
    )
    cases = [case_public]
    if extra_private:
        # Private-only statement: FOUND, never disclosed publicly.
        case_private, _, _ = open_exception_case(
            env, svc, request_key="sel-private", signals=("violation",), tick_at=None
        )
        cases.append(case_private)
    else:
        case_private = None
    rep = svc.tick(now=T1_30)
    by_case = {item["case_id"]: item["claim_id"] for item in rep["exception_reports"]}
    public_claim = by_case[case_public]
    private_claim = by_case.get(case_private) if case_private else None
    disclosed = svc.disclose_statement(claim_id=public_claim, actor_id="user:client", now=T2_10)
    assert disclosed["visibility"] == "PUBLIC"
    return {
        "room": room,
        "svc": svc,
        "public_case": case_public,
        "public_claim": public_claim,
        "private_case": case_private,
        "private_claim": private_claim,
    }


def test_public_disclosed_history_differs_from_fully_authorised_history(env):
    world_a = _selective_world(env, extra_private=False)
    world_b = _selective_world(env, extra_private=True)
    as_of = T3

    with env.use(world_a["room"]):
        pub_a = query("public", "user:subject", as_of=as_of, limit=500)
        self_a = query("user:subject", "user:subject", as_of=as_of, limit=500)
    with env.use(world_b["room"]):
        pub_b = query("public", "user:subject", as_of=as_of, limit=500)
        unauth_b = query("user:mallory", "user:subject", as_of=as_of, limit=500)
        self_b = query("user:subject", "user:subject", as_of=as_of, limit=500)

    # Public statements: only NOT_FOUND, and only the one public record.
    for pub, world in ((pub_a, world_a), (pub_b, world_b)):
        assert pub["coverage"]["visible_record_count"] == 1
        assert pub["summary"]["attestation"]["statements_by_conclusion"] == {"NOT_FOUND": 1}
        assert records_of(pub, classification="statement_not_found_in_scope")
        assert world["public_claim"] in blob(pub)
        assert world["public_case"] in blob(pub)
        assert pub["coverage"]["public_only"] is True
        assert pub["coverage"]["complete"] is False
        if world["private_claim"]:
            assert world["private_claim"] not in blob(pub)
            assert world["private_case"] not in blob(pub)
        assert "FOUND" not in {r.get("classification") for r in pub["records"]}
    assert "private" not in {r.get("classification") for r in pub_b["records"]}

    # Two worlds differing only in an undisclosed private case: public and
    # unauthorised views are identical up to random identifiers; authorised
    # history differs and reveals the additional private finding.
    assert normalise_result(pub_a) == normalise_result(pub_b)
    assert normalise_result(unauth_b) == normalise_result(pub_b)
    assert normalise_result(self_a) != normalise_result(self_b)
    assert self_b["coverage"]["visible_record_count"] > self_a["coverage"]["visible_record_count"]
    assert self_b["summary"]["attestation"]["statements_by_conclusion"] == {"FOUND": 1, "NOT_FOUND": 1}
    assert records_of(self_b, classification="statement_found_in_scope")
    assert world_b["private_claim"] in blob(self_b)
    assert world_b["private_case"] in blob(self_b)
    # Both authorised views have explicit limits, not a clean bill.
    for view in (self_a, self_b):
        assert view["coverage"]["complete"] is False
        assert view["view"]["access_basis"] == "self_or_operator"
        assert view["summary"]["attestation"]["statements_by_conclusion"].get("NOT_FOUND") == 1
        assert "not proof" in " ".join(r["summary"] for r in records_of(view, classification="statement_not_found_in_scope")).lower()
    assert_no_scoring(self_b)


# ---------------------------------------------------------------------------
# 3. as_of boundaries; corrections / withdrawals; public disclosure timing
# ---------------------------------------------------------------------------


def test_as_of_old_views_cannot_see_future_corrections_or_withdrawals(env):
    env.new_room()
    svc = env.service()
    env.set_time(T1)
    case_id, claim_old, _ = open_exception_case(
        env, svc, request_key="corr-1", signals=("violation",), request_overrides={"fee": 100.0}
    )
    assert claim_old
    # Public disclosure of the original statement at 11:10.
    svc.disclose_statement(claim_id=claim_old, actor_id="user:client", now=T2_10)
    # Case closes at 11:06 (before corrections).
    svc.tick(now=T2_6)
    # Voluntary correction at 12:00 (NOT visible publicly until 13:00).
    correction = svc.correct_statement(
        case_id=case_id,
        actor_id="registry:default",
        new_conclusion="NOT_FOUND",
        reason="the invoice was unrelated consulting",
        request_key="corr-1",
        now=T3,
    )
    claim_new = correction["claim_id"]
    svc.disclose_statement(claim_id=claim_new, actor_id="user:client", now=T4)
    withdrawn = svc.withdraw_statement(claim_id=claim_new, actor_id="registry:default", reason="superseded", now=T5)
    assert withdrawn["validity_status"] == "WITHDRAWN"

    # ---- authorised self views at each cutoff ----
    early = query("user:subject", "user:subject", as_of=T1, limit=500)
    before = query("user:subject", "user:subject", as_of=T1_31, limit=500)
    at_correction = query("user:subject", "user:subject", as_of=T3, limit=500)
    at_withdrawal = query("user:subject", "user:subject", as_of=T5, limit=500)

    assert early["coverage"]["visible_record_count"] >= 1
    early_case = records_of(early, record_type="certification_case")[0]
    assert early_case["classification"] == "in_progress_certification"
    assert early_case["details"]["status_as_of"] == "UNDER_REVIEW"
    assert not records_of(early, category="statements")
    # Only the fee escrow exists at 10:00; the 10:30 release is a future record.
    assert {r["classification"] for r in records_of(early, category="payments")} == {"fee_escrow"}

    before_case = records_of(before, record_type="certification_case")[0]
    assert before_case["details"]["status_as_of"] == "ISSUED"
    assert before_case["details"]["closed_at_as_of"] is None  # closed at 11:06, not 10:31
    assert {r["classification"] for r in records_of(before, category="payments")} == {"fee_escrow", "fee_release"}
    before_stmt = records_of(before, category="statements")[0]
    assert before_stmt["details"]["conclusion"] == "FOUND"
    assert before_stmt["details"]["validity_status_as_of"] == "ACTIVE"
    assert before_stmt["details"]["superseded_by_claim_id_as_of"] is None
    assert before_stmt["details"]["superseded_at_as_of"] is None
    assert before_stmt["details"]["withdrawn_at_as_of"] is None
    assert not records_of(before, category="judgment_corrections")
    assert "NOT_FOUND" not in {r["details"].get("conclusion") for r in before["records"] if "details" in r}

    # At 12:00: original SUPERSEDED, new correction ACTIVE (case already closed).
    old_claim_rec = [r for r in records_of(at_correction, category="statements") if r["details"]["claim_id"] == claim_old][0]
    assert old_claim_rec["details"]["validity_status_as_of"] == "SUPERSEDED"
    assert old_claim_rec["details"]["superseded_by_claim_id_as_of"] == claim_new
    corr_rec = records_of(at_correction, classification="voluntary_correction")[0]
    assert corr_rec["details"]["conclusion"] == "NOT_FOUND"
    assert corr_rec["details"]["judgment_change"]["changed"] is True
    assert corr_rec["details"]["judgment_change"]["from_conclusion"] == "FOUND"
    assert corr_rec["details"]["judgment_change"]["to_conclusion"] == "NOT_FOUND"
    assert at_correction["summary"]["attestation"]["voluntary_corrections"] == 1
    assert at_correction["summary"]["attestation"]["withdrawals"] == 0
    assert records_of(at_correction, record_type="certification_case")[0]["details"]["closed_at_as_of"] == T2_6

    # At 14:00: correction WITHDRAWN plus a separate append-only withdrawal record.
    corr_at_t5 = [r for r in records_of(at_withdrawal, category="judgment_corrections") if r["details"].get("claim_id") == claim_new]
    corr_claim = [r for r in corr_at_t5 if r["record_type"] == "correction_statement"][0]
    assert corr_claim["details"]["validity_status_as_of"] == "WITHDRAWN"
    assert corr_claim["details"]["withdrawn_at_as_of"] == T5
    withdrawal_rec = records_of(at_withdrawal, classification="withdrawal")[0]
    assert withdrawal_rec["details"]["claim_id"] == claim_new
    assert at_withdrawal["summary"]["attestation"]["withdrawals"] == 1
    assert "does not reverse past payments" in " ".join(withdrawal_rec["caveats"]).lower()
    # Old 12:00 view still sees the correction ACTIVE (no future leak).
    assert query("user:subject", "user:subject", as_of=T3, limit=500)["summary"]["attestation"]["withdrawals"] == 0

    # ---- public views: only disclosed records; non-public correction and
    # withdrawal are not leaked by validity status or ids ----
    pub_before_disclosure = query("public", "user:subject", as_of=T2, limit=500)
    assert pub_before_disclosure["coverage"]["visible_record_count"] == 0
    assert claim_old not in blob(pub_before_disclosure)
    pub_at_old = query("public", "user:subject", as_of=T2_30, limit=500)
    assert pub_at_old["coverage"]["visible_record_count"] == 1
    assert records_of(pub_at_old, classification="statement_found_in_scope")
    assert claim_new not in blob(pub_at_old)
    # A correction to a publicly disclosed statement inherits PUBLIC visibility
    # at issue (12:00), so at 12:00+ public scope shows old SUPERSEDED + correction;
    # the 11:30 public view above still saw only the old ACTIVE version.
    pub_after_correction = query("public", "user:subject", as_of=T3, limit=500)
    assert pub_after_correction["coverage"]["visible_record_count"] == 2
    assert {r["classification"] for r in pub_after_correction["records"]} == {
        "statement_found_in_scope",
        "voluntary_correction",
    }
    old_pub_2 = [r for r in pub_after_correction["records"] if r["details"]["claim_id"] == claim_old][0]
    assert old_pub_2["details"]["validity_status_as_of"] == "SUPERSEDED"
    assert old_pub_2["details"]["superseded_by_claim_id_as_of"] == claim_new
    corr_pub = records_of(pub_after_correction, classification="voluntary_correction")[0]
    assert corr_pub["details"]["judgment_change"]["changed"] is True
    # Withdrawal at 14:00 is not publicly disclosed: public scope does not reveal
    # it and keeps the disclosed correction as ACTIVE; the old public claim
    # remains SUPERSEDED.
    pub_at_withdrawal = query("public", "user:subject", as_of=T5, limit=500)
    assert {r["classification"] for r in pub_at_withdrawal["records"]} == {
        "statement_found_in_scope",
        "voluntary_correction",
    }
    corr_pub_t5 = records_of(pub_at_withdrawal, classification="voluntary_correction")[0]
    assert corr_pub_t5["details"]["validity_status_as_of"] == "ACTIVE"
    assert corr_pub_t5["details"]["withdrawn_at_as_of"] is None
    assert not records_of(pub_at_withdrawal, classification="withdrawal")
    assert_no_scoring(at_withdrawal)


# ---------------------------------------------------------------------------
# 4. Challenge rulings: upheld / overturned / insufficient material
# ---------------------------------------------------------------------------


def _challenge_case_request(**overrides):
    kwargs = {
        "mode": "EXCEPTION",
        "fee": 0.0,
        "challenge_window_seconds": 300,
        "guarantee_limit": 5000.0,
        "challenge_deposit": 200.0,
        "challenge_policy": challenge_policy(),
        "review_policy": independent_review(),
    }
    kwargs.update(overrides)
    return base_request(**kwargs)


def test_challenge_rulings_are_distinguished_and_overturn_is_not_fault(env):
    env.new_room()
    svc = env.service()
    env.set_time(T1)
    env.fund("registry:default:bond", 20_000.0)

    # Three cases: OVERTURNED, UPHELD, INSUFFICIENT_MATERIAL.
    c_over, _, _ = open_exception_case(
        env, svc, request_key="ch-overturn", open_at=T1, tick_at=None,
        request_overrides={"challenge_policy": challenge_policy(), "review_policy": independent_review(), "guarantee_limit": 5000.0, "challenge_deposit": 200.0},
    )
    c_up, _, _ = open_exception_case(
        env, svc, request_key="ch-upheld", open_at=T1, tick_at=None,
        request_overrides={"challenge_policy": challenge_policy(), "review_policy": independent_review(), "guarantee_limit": 5000.0, "challenge_deposit": 200.0},
    )
    c_ins, _, _ = open_exception_case(
        env, svc, request_key="ch-insufficient", open_at=T1, tick_at=None,
        request_overrides={"challenge_policy": challenge_policy(), "review_policy": independent_review(), "guarantee_limit": 5000.0, "challenge_deposit": 200.0},
    )
    rep = svc.tick(now=T1_30)
    by_case = {item["case_id"]: item["claim_id"] for item in rep["exception_reports"]}
    assert set(by_case) == {c_over, c_up, c_ins}
    assert svc.adapter_call_count() == 3  # one exception decision per case only

    r_over = submit_challenge(svc, case_id=c_over, claim_id=by_case[c_over], request_key="ch-over-1", signals=("compliant",), now=T1_31)
    r_up = submit_challenge(svc, case_id=c_up, claim_id=by_case[c_up], request_key="ch-up-1", signals=("violation",), now=T1_31)
    r_ins = submit_challenge(svc, case_id=c_ins, claim_id=by_case[c_ins], request_key="ch-ins-1", signals=None, now=T1_31)
    assert r_over["status"] == "OPEN" and r_up["status"] == "OPEN" and r_ins["status"] == "OPEN"

    res_over = svc.review_challenge(r_over["challenge_id"], now=T1_32)
    res_up = svc.review_challenge(r_up["challenge_id"], now=T1_32)
    res_ins = svc.review_challenge(r_ins["challenge_id"], now=T1_32)
    assert res_over["ruling"] == "OVERTURNED" and res_over["claim_id"]
    assert res_up["ruling"] == "UPHELD" and res_up["claim_id"] is None
    assert res_ins["ruling"] == "INSUFFICIENT_MATERIAL" and res_ins["claim_id"] is None

    # Adapter calls were only the three report decisions + three reviews; credit
    # history reads add none (asserted again after reading below).
    calls_after_setup = svc.adapter_call_count()
    assert calls_after_setup == 6

    view = query("user:subject", "user:subject", as_of=T3, limit=500, attestation=svc)
    assert svc.adapter_call_count() == calls_after_setup

    challenges = records_of(view, record_type="challenge_ruling")
    assert {r["classification"] for r in challenges} == {
        "challenge_overturned",
        "challenge_upheld",
        "challenge_insufficient_material",
    }
    assert view["summary"]["attestation"]["challenges_by_ruling"] == {
        "INSUFFICIENT_MATERIAL": 1,
        "OVERTURNED": 1,
        "UPHELD": 1,
    }
    over_rec = records_of(view, classification="challenge_overturned")[0]
    up_rec = records_of(view, classification="challenge_upheld")[0]
    ins_rec = records_of(view, classification="challenge_insufficient_material")[0]
    assert over_rec["details"]["ruling_as_of"] == "OVERTURNED"
    assert up_rec["details"]["ruling_as_of"] == "UPHELD"
    assert ins_rec["details"]["ruling_as_of"] == "INSUFFICIENT_MATERIAL"
    # No automatic fault/intent labels from rulings.
    assert "not a finding" in " ".join(up_rec["caveats"]).lower()
    assert "not an automatic penalty" in " ".join(ins_rec["caveats"]).lower()
    assert "not who was at fault" in over_rec["summary"].lower() or "not who was at fault" in " ".join(over_rec["caveats"]).lower()

    # Overturned review appends a correction claim; it is recorded as a judgment
    # change by review, distinct from a voluntary correction.
    corr = records_of(view, classification="judgment_overturned_by_review")
    assert len(corr) == 1
    assert corr[0]["details"]["conclusion"] == "NOT_FOUND"
    assert corr[0]["details"]["judgment_change"]["changed"] is True
    assert corr[0]["details"]["judgment_change"]["from_conclusion"] == "FOUND"
    assert view["summary"]["attestation"]["judgment_overturned_by_review"] == 1
    assert view["summary"]["attestation"]["voluntary_corrections"] == 0
    assert view["summary"]["attestation"]["withdrawals"] == 0
    # Upheld/insufficient cases did not change their FOUND statements.
    assert view["summary"]["attestation"]["statements_by_conclusion"] == {"FOUND": 3, "NOT_FOUND": 1}

    # Money: guarantee payout from the reserved bond + deposit refund + review fee;
    # every record is confirmed by matching ledger entries.
    payments = records_of(view, category="payments")
    by_kind: dict[str, list[dict]] = {}
    for payment in payments:
        by_kind.setdefault(payment["classification"], []).append(payment)
        assert payment["details"]["ledger_confirmed"] is True
        assert payment["details"]["ledger_entry_count"] >= 2
    assert len(by_kind["guarantee_payout"]) == 1 and by_kind["guarantee_payout"][0]["details"]["amount"] == 1000.0
    assert by_kind["guarantee_payout"][0]["details"]["subject_direction"] == "inflow_to_subject"
    assert len(by_kind["challenge_deposit"]) == 3  # all three challenges paid the 200 deposit
    assert len(by_kind["deposit_refund"]) == 3
    assert "review_fee" in by_kind
    # Bond reservation records are visible to the operator (not to a party view);
    # here the subject self-view sees the case guarantee as a beneficiary, not obligor.
    case_guarantees = records_of(view, category="certification_cases")
    assert len(case_guarantees) == 3
    for case_rec in case_guarantees:
        cg = case_rec["details"]["case_guarantee"]
        assert cg["obligor_service_id"] == "registry:default"
        assert cg["obligee_role"] == "client/beneficiary"
        assert cg["guarantee_limit"] == 5000.0
    assert view["guarantees"]["shared_bond_account"]["status"] == "not_disclosed_to_observer"
    assert_no_scoring(view)

    # Operator view: all three reservations share the bond; nominal limits are
    # not independent full coverage, and as-of capacity reflects real payouts.
    op_view = query("registry:default", "registry:default", as_of=T3, limit=500, attestation=svc)
    bond = op_view["guarantees"]["shared_bond_account"]
    assert bond["status"] == "visible_to_operator"
    acct = bond["bond_accounts_as_of"][0]
    assert acct["bond_account"] == "registry:default:bond"
    assert acct["bonded_cash_as_of"] == pytest.approx(20_000.0 - 1000.0 - 50.0)
    assert acct["active_reserved_as_of"] == 0.0
    assert acct["independent_full_coverage_for_each_case"] is False
    assert acct["shared_across_cases"] is True
    assert any("not additive independent coverage" in c for c in acct["caveats"])

    # Public view has none of the private rulings or guarantee data.
    pub = query("public", "user:subject", as_of=T3, limit=500, attestation=svc)
    assert pub["coverage"]["visible_record_count"] == 0
    assert r_over["challenge_id"] not in blob(pub)
    assert "registry:default:bond" not in blob(pub)


# ---------------------------------------------------------------------------
# 5. Pending / late / no-review challenges; no future ruling leak
# ---------------------------------------------------------------------------


def test_pending_late_and_no_review_challenges_and_as_of(env):
    env.new_room()
    svc = env.service()
    env.set_time(T1)
    no_fee_policy = {
        "eligible": ["PARTIES"],
        "deposit": 200.0,
        "max_challenges": 1,
        "on_overturn": {"payout_amount": 0.0},
        "on_uphold": {},
        "on_insufficient": {},
    }
    no_guarantee_no_fee_request = {
        "challenge_policy": no_fee_policy,
        "review_policy": independent_review(),
        "guarantee_limit": 0.0,
        "challenge_deposit": 200.0,
    }
    c_pending, _, _ = open_exception_case(
        env, svc, request_key="pend-1", open_at=T1, tick_at=None, request_overrides=no_guarantee_no_fee_request
    )
    c_late, _, _ = open_exception_case(
        env, svc, request_key="late-1", open_at=T1, tick_at=None, request_overrides=no_guarantee_no_fee_request
    )
    c_noreview, _, _ = open_exception_case(
        env, svc, request_key="norev-1", open_at=T1, tick_at=None,
        request_overrides={
            "challenge_policy": {"eligible": ["PARTIES"], "deposit": 100.0, "max_challenges": 1, "on_overturn": {"payout_amount": 0.0}, "on_uphold": {}, "on_insufficient": {}},
            "review_policy": {"mode": "SELF_FINAL"},
            "guarantee_limit": 0.0,
            "challenge_deposit": 100.0,
        },
    )
    rep = svc.tick(now=T1_30)
    by_case = {item["case_id"]: item["claim_id"] for item in rep["exception_reports"]}
    assert set(by_case) == {c_pending, c_late, c_noreview}

    r_pending = submit_challenge(svc, case_id=c_pending, claim_id=by_case[c_pending], request_key="pend-ch", signals=("compliant",), now=T1_31)
    r_noreview = submit_challenge(svc, case_id=c_noreview, claim_id=by_case[c_noreview], request_key="norev-ch", signals=("compliant",), now=T1_31)
    r_late = submit_challenge(svc, case_id=c_late, claim_id=by_case[c_late], request_key="late-ch", signals=("compliant",), now=T2_2)
    assert r_pending["status"] == "OPEN"
    assert r_noreview["status"] == "NO_REVIEW" and r_noreview["final"] is True
    assert r_late["status"] == "LATE" and r_late["final"] is True and r_late["deposit_paid"] is False

    # As of 11:03: pending challenge has no ruling; late/no-review are final at filing.
    view = query("user:subject", "user:subject", as_of=T2_3, limit=500, attestation=svc)
    classes = {r["classification"] for r in records_of(view, record_type="challenge_ruling")}
    assert classes == {"challenge_pending", "challenge_late", "challenge_no_review"}
    pending_rec = records_of(view, classification="challenge_pending")[0]
    assert pending_rec["details"]["ruling_as_of"] is None
    assert pending_rec["details"]["final_as_of"] is False
    assert pending_rec["details"]["status_as_of"] == "PENDING"
    assert records_of(view, classification="challenge_late")[0]["details"]["deposit_amount"] == 0.0
    noreview_rec = records_of(view, classification="challenge_no_review")[0]
    assert noreview_rec["details"]["ruling_as_of"] == "NO_REVIEW"
    assert "not replaced" in noreview_rec["summary"].lower()
    pending_case = next(r for r in records_of(view, record_type="certification_case") if r["details"]["case_id"] == c_pending)
    assert pending_case["classification"] == "challenged_certification"
    assert pending_case["details"]["status_as_of"] == "CHALLENGED"
    assert any("challenge" in note for note in pending_case["details"]["pending_notes"])
    late_case = next(r for r in records_of(view, record_type="certification_case") if r["details"]["case_id"] == c_late)
    assert late_case["details"]["status_as_of"] == "ISSUED"

    # Pending challenge has deposit escrowed, no review fee or payout yet.
    payments_early = records_of(view, category="payments")
    assert any(p["classification"] == "challenge_deposit" for p in payments_early)
    assert not records_of(view, classification="guarantee_payout")
    assert not records_of(view, classification="review_fee")
    # No-review deposit was charged and refunded; late challenge charged nothing.
    for payment in payments_early:
        assert payment["details"]["ledger_confirmed"] is True

    # Now review the pending challenge at 14:00; an 11:03 view must remain pending
    # and not leak the future OVERTURNED ruling.
    res = svc.review_challenge(r_pending["challenge_id"], now=T5)
    assert res["ruling"] == "OVERTURNED"
    view_t3_30 = query("user:subject", "user:subject", as_of=T3, limit=500, attestation=svc)
    still_pending = records_of(view_t3_30, classification="challenge_pending")
    assert len(still_pending) == 1 and still_pending[0]["details"]["ruling_as_of"] is None
    assert not records_of(view_t3_30, classification="challenge_overturned")
    late_view = query("user:subject", "user:subject", as_of=T5, limit=500, attestation=svc)
    assert records_of(late_view, classification="challenge_overturned")
    # Late/no-review records remain as recorded.
    assert records_of(late_view, classification="challenge_late")
    assert records_of(late_view, classification="challenge_no_review")
    assert_no_scoring(late_view)


# ---------------------------------------------------------------------------
# 6. Service exit / missing reports: non-completion is not a finding
# ---------------------------------------------------------------------------


def test_service_exit_and_missing_reports_are_non_completion_not_judgment(env):
    env.new_room()
    spy = SpyAdapter()
    svc = env.service(adapters={"offline:deterministic": spy})
    env.set_time(T1)
    case_id = open_periodic_case(
        env, svc, request_key="periodic-exit", confirmed=False,
        request_overrides={"fee": 30.0},
    )
    assert cash("user:client") == 100_000.0 - 30.0
    svc.complete_exit(service_id="registry:default", operator_id="registry:default", note="offline", now=T1)
    rep1 = svc.tick(now=T1_30)
    rep2 = svc.tick(now=T2)
    assert rep1["adapter_calls"] == 0 and rep2["adapter_calls"] == 0
    assert svc.adapter_call_count() == 0
    svc.tick(now=T2_6)  # closes the case; fee refunded
    assert svc.adapter_call_count() == 0
    calls_before = svc.adapter_call_count()

    # The service operator view carries the service lifecycle exit record and
    # the cases/statements its operator may read.
    view = query("registry:default", "registry:default", as_of=T2_6, limit=500, attestation=svc)
    assert svc.adapter_call_count() == calls_before == 0

    statements = records_of(view, category="service_completion")
    assert len(statements) == 2
    assert {r["classification"] for r in statements} == {"service_non_completion"}
    assert all(r["details"]["conclusion"] == "NO_REPORT" for r in statements)
    assert all(r["details"]["investigated"] is False for r in statements)
    assert all("not a finding" in r["summary"].lower() for r in statements)
    assert view["summary"]["attestation"]["service_non_completion"] == 2
    assert view["summary"]["attestation"]["voluntary_corrections"] == 0
    assert view["summary"]["attestation"]["judgment_overturned_by_review"] == 0

    lifecycle = records_of(view, category="service_lifecycle")
    assert {r["classification"] for r in lifecycle} == {"service_exit"}
    assert lifecycle[0]["details"]["operator_note"] is None  # private operator note not exposed

    case_rec = records_of(view, record_type="certification_case")[0]
    assert case_rec["details"]["case_id"] == case_id
    assert case_rec["details"]["status_as_of"] == "CLOSED"
    assert case_rec["details"]["closed_at_as_of"] == T2_6
    assert case_rec["details"]["outcome_quality"] == "non_completion"
    assert case_rec["classification"] == "completed_certification"
    assert case_rec["details"]["periods_missing_as_of"] == 2
    assert case_rec["details"]["periods_reported_as_of"] == 0
    assert case_rec["details"]["fee_status_as_of"] == "REFUNDED"
    # Service non-completion is not a commitment default or a judgment change.
    assert not records_of(view, category="contracts")
    assert not records_of(view, classification="commitment_not_honored")
    # Only procedural non-completion: no FOUND/NOT_FOUND finding.
    assert view["summary"]["attestation"]["statements_by_conclusion"] == {"NO_REPORT": 2}
    assert_no_scoring(view)


# ---------------------------------------------------------------------------
# 7. Contracts: performed vs not honored, funds vs non-cash cause, ledger link
# ---------------------------------------------------------------------------


def test_contract_performance_default_cause_and_ledger_consistency(env):
    env.new_room()
    env.fund("user:cashpayer", 0.0)
    env.fund("user:cashpayee", 0.0)
    env.fund("user:richpayer", 10_000.0)
    env.fund("user:richpayee", 0.0)
    env.fund("user:eqpayer", 0.0)
    env.fund("user:eqpayee", 0.0)
    env.fund("user:outsider", 0.0)

    # Cash default (0 balance), settled case, non-cash resource default.
    cash_cid, cash_svc = create_active_contract(
        env, terms={"transfers": cash_transfers(payer="user:cashpayer", payee="user:cashpayee", amount=5000.0)},
        parties=["user:cashpayer", "user:cashpayee"], required_signers=["user:cashpayer", "user:cashpayee"],
        creator="user:cashpayer", now=T1, title="cash promise",
    )
    settled_cid, settled_svc = create_active_contract(
        env, terms={"transfers": cash_transfers(payer="user:richpayer", payee="user:richpayee", amount=4000.0)},
        parties=["user:richpayer", "user:richpayee"], required_signers=["user:richpayer", "user:richpayee"],
        creator="user:richpayer", now=T1, title="settled promise",
    )
    equity_cid, equity_svc = create_active_contract(
        env, terms={"transfers": equity_transfers(payer="user:eqpayer", payee="user:eqpayee")},
        parties=["user:eqpayer", "user:eqpayee"], required_signers=["user:eqpayer", "user:eqpayee"],
        creator="user:eqpayer", now=T1, title="equity promise",
    )
    env.set_time(T2)
    cash_svc.settle_contract(contract_id=cash_cid, actor_id="user:cashpayer")
    settled_svc.settle_contract(contract_id=settled_cid, actor_id="user:richpayer")
    equity_svc.settle_contract(contract_id=equity_cid, actor_id="user:eqpayer")
    assert cash("user:richpayer") == 6000.0 and cash("user:richpayee") == 4000.0
    assert cash("user:cashpayer") == 0.0 and cash("user:eqpayer") == 0.0

    # ---- cash payer sees actual funds insufficient (own account readable) ----
    payer_view = query("user:cashpayer", "user:cashpayer", as_of=T3, limit=500)
    payer_contract = next(r for r in records_of(payer_view, category="contracts") if r["details"]["contract_id"] == cash_cid)
    assert payer_contract["classification"] == "commitment_not_honored"
    assert payer_contract["details"]["status_as_of"] == "DEFAULTED"
    assert payer_contract["details"]["fill_ratio_as_of"] == 0.0
    cause = payer_contract["details"]["cause"]
    assert cause["classification"] == "actual_funds_insufficient" and cause["status"] == "recorded"
    assert cause["disclosed_causes"][0]["reason"] == "insufficient_cash"
    assert cause["disclosed_causes"][0]["required"] == 5000.0 and cause["disclosed_causes"][0]["available"] == 0.0
    assert payer_contract["details"]["actual_payment_evidence"] == "no_ledger_entries_linked_to_settlement_event"
    assert "fill_ratio < 1" in " ".join(payer_contract["caveats"])
    assert "bad faith" in " ".join(payer_contract["caveats"]).lower()
    assert payer_view["summary"]["contracts"]["cause_classification"].get("actual_funds_insufficient") == 1

    # ---- cash payee (contract party, not account controller): cause withheld ----
    payee_view = query("user:cashpayee", "user:cashpayee", as_of=T3, limit=500)
    payee_contract = next(r for r in records_of(payee_view, category="contracts") if r["details"]["contract_id"] == cash_cid)
    assert payee_contract["classification"] == "commitment_not_honored"
    assert payee_contract["details"]["cause"]["classification"] == "cause_not_disclosed"
    assert payee_contract["details"]["cause"]["status"] == "insufficient_permission"
    assert payee_contract["details"]["cause"]["disclosed_causes"] == []
    assert payee_contract["details"]["cause"]["undisclosed_non_ok_count"] == 1
    assert "insufficient_cash" not in blob(payee_contract)
    assert "missing or withheld" not in blob(payee_contract).lower()
    assert "whether the shortfall was cash shortage or another resource is not disclosed" in payee_contract["summary"] or "not disclosed" in blob(payee_contract)
    assert "no funds-shortage conclusion" in " ".join(payee_contract["caveats"]).lower()

    # ---- outsider gets only public view: no contract, no case, no payer info ----
    outsider_view = query("user:outsider", "user:cashpayer", as_of=T3, limit=500)
    assert outsider_view["view"]["scope"] == "PUBLIC"
    assert outsider_view["coverage"]["visible_record_count"] == 0
    assert cash_cid not in blob(outsider_view) and "cash promise" not in blob(outsider_view)

    # ---- as_of before default (active) and before creation ----
    before_default = query("user:cashpayer", "user:cashpayer", as_of=T1_30, limit=500)
    pending_rec = next(r for r in records_of(before_default, category="contracts") if r["details"]["contract_id"] == cash_cid)
    assert pending_rec["classification"] == "commitment_pending"
    assert pending_rec["details"]["status_as_of"] == "ACTIVE"
    assert pending_rec["details"]["cause"]["classification"] == "not_applicable"
    before_creation = query("user:cashpayer", "user:cashpayer", as_of=T0, limit=500)
    assert not records_of(before_creation, category="contracts")

    # ---- settled contract: actual flows match real ledger entries ----
    settled_payer_view = query("user:richpayer", "user:richpayer", as_of=T3, limit=500)
    settled_rec = next(r for r in records_of(settled_payer_view, category="contracts") if r["details"]["contract_id"] == settled_cid)
    assert settled_rec["classification"] == "commitment_performed"
    assert settled_rec["details"]["status_as_of"] == "SETTLED"
    assert settled_rec["details"]["fill_ratio_as_of"] == 1.0
    flow = settled_rec["details"]["actual_flows_as_of"]
    assert len(flow) == 1 and flow[0]["account_id"] == "user:richpayer" and flow[0]["asset_type"] == "CASH"
    assert flow[0]["net_delta"] == -4000.0 and flow[0]["entry_count"] == 1
    sid = settled_rec["details"]["settlement_event_ids"][0]
    ledger = ledger_rows("user:richpayer")
    assert len(ledger) == 1
    assert ledger[0]["event_id"] == sid and ledger[0]["delta"] == -4000.0
    assert settled_rec["details"]["actual_payment_evidence"] == "ledger_entries_linked_and_readable"
    assert settled_rec["details"]["settlement_ledger_entry_count"] == 2  # debit + credit
    assert settled_rec["details"]["subject_readable_ledger_entry_count"] == 1
    assert settled_rec["details"]["economic_substance"]["status"] == "unknown"
    payee_settled = query("user:richpayee", "user:richpayee", as_of=T3, limit=500)
    payee_rec = next(r for r in records_of(payee_settled, category="contracts") if r["details"]["contract_id"] == settled_cid)
    assert payee_rec["details"]["actual_flows_as_of"][0]["net_delta"] == 4000.0
    assert "not a statement of total liability" in blob(payee_rec).lower()

    # ---- non-cash default: commitment not honored but NOT actual funds shortage ----
    equity_view = query("user:eqpayer", "user:eqpayer", as_of=T3, limit=500)
    equity_rec = next(r for r in records_of(equity_view, category="contracts") if r["details"]["contract_id"] == equity_cid)
    assert equity_rec["classification"] == "commitment_not_honored"
    eq_cause = equity_rec["details"]["cause"]
    assert eq_cause["classification"] == "non_cash_resource_unavailable"
    assert eq_cause["disclosed_causes"][0]["reason"] == "insufficient_position"
    assert eq_cause["disclosed_causes"][0]["asset_type"] == "EQUITY"
    assert "insufficient_cash" not in blob(eq_cause)
    assert "actual_funds_insufficient" not in {r["details"]["cause"]["classification"] for r in records_of(equity_view, category="contracts")}
    # Guarantee/credit exposure stays explicitly unknown / not total.
    assert equity_view["guarantees"]["total_exposure"]["status"] == "unknown"
    assert equity_view["guarantees"]["total_exposure"]["registered_nominal_limits_are_not_total_exposure"] is True
    assert_no_scoring(payer_view)
    assert_no_scoring(equity_view)


# ---------------------------------------------------------------------------
# 8. Free-form DSL contract: economic substance unknown, not total exposure
# ---------------------------------------------------------------------------


def test_free_dsl_contract_exposure_is_unknown_and_not_a_registered_guarantee(env):
    env.new_room()
    env.set_time(T1)
    env.fund("user:alice", 5000.0)
    env.fund("user:bob", 0.0)
    title = "全风险保本承诺（自述，不构成登记担保）"
    cid, _service = create_active_contract(
        env, terms={
            "transfers": cash_transfers(payer="user:alice", payee="user:bob", amount=100.0),
            "side_letter": "promises to cover every possible loss of every counterparty forever",
        },
        parties=["user:alice", "user:bob"], required_signers=["user:alice", "user:bob"],
        creator="user:alice", now=T1, title=title,
    )
    view = query("user:alice", "user:alice", as_of=T1_30, limit=500)
    contract_rec = next(r for r in records_of(view, category="contracts") if r["details"]["contract_id"] == cid)
    assert contract_rec["classification"] == "commitment_pending"
    assert contract_rec["details"]["economic_substance"]["status"] == "unknown"
    assert "not classified" in contract_rec["details"]["economic_substance"]["reason"]
    assert contract_rec["details"]["status_as_of"] == "ACTIVE"
    assert contract_rec["details"]["actual_payment_evidence"] == "no_settlement_event_recorded"
    # Title is quoted metadata, not a guarantee registration.
    guarantees = view["guarantees"]
    assert guarantees["layers"]["registered"]["items"] == []
    assert guarantees["other_contract_exposure"]["status"] == "unknown"
    assert guarantees["other_contract_exposure"]["visible_contract_count"] == 1
    assert guarantees["total_exposure"]["status"] == "unknown"
    assert guarantees["total_exposure"]["registered_nominal_limits_are_not_total_exposure"] is True
    assert "not the subject's whole risk" in " ".join(guarantees["caveats"])
    # No fabricated registered guarantee amount from the contract title/text.
    assert "every possible loss" not in blob(guarantees)
    assert_no_scoring(view)

    outsider = query("user:mallory", "user:alice", as_of=T1_30, limit=500)
    assert outsider["coverage"]["visible_record_count"] == 0
    assert outsider["guarantees"]["other_contract_exposure"]["visible_contract_count"] == "not_visible_in_public_scope"
    assert cid not in blob(outsider)


# ---------------------------------------------------------------------------
# 9. Pagination, as_of cursor, reconnect, concurrency, read-only, zero adapter
# ---------------------------------------------------------------------------


def test_pagination_cursor_stability_reconnect_concurrency_and_zero_side_effects(env):
    room = env.new_room()
    spy = SpyAdapter()
    svc = env.service(adapters={"offline:deterministic": spy})
    env.set_time(T1)
    env.fund("registry:default:bond", 20_000.0)
    cid, claim_id, _ = open_exception_case(
        env, svc, request_key="page-1",
        request_overrides={"challenge_policy": challenge_policy(), "review_policy": independent_review(), "guarantee_limit": 5000.0, "challenge_deposit": 200.0},
    )
    ch = submit_challenge(svc, case_id=cid, claim_id=claim_id, request_key="page-ch", signals=("compliant",), now=T1_31)
    rv = svc.review_challenge(ch["challenge_id"], now=T1_32)
    assert rv["ruling"] == "OVERTURNED"
    env.set_time(T6)
    calls_before = svc.adapter_call_count()
    fingerprint_before = db_fingerprint()

    full = query("user:subject", "user:subject", as_of=T3, limit=500, attestation=svc)
    total = full["coverage"]["visible_record_count"]
    assert total >= 7 and len(full["records"]) == total
    assert full["page"]["has_more"] is False and full["page"]["next_cursor"] is None

    # Stable repeat, same cutoff.
    assert query("user:subject", "user:subject", as_of=T3, limit=500, attestation=svc) == full

    # Paginate with limit=2 and no explicit as_of on later pages; advance the
    # economic clock between pages to prove the cursor pins the original as_of.
    collected: list[dict] = []
    cursor = None
    pages = 0
    while True:
        page = credit.build_credit_history(
            "user:subject", "user:subject", as_of=T3 if cursor is None else None,
            limit=2, cursor=cursor, attestation=svc,
        )
        assert page["page"]["total_visible"] == total
        assert page["page"]["limit"] == 2
        assert page["page"]["returned"] <= 2
        assert page["as_of"] == T3
        collected.extend(page["records"])
        pages += 1
        if not page["page"]["has_more"]:
            assert page["page"]["next_cursor"] is None
            break
        cursor = page["page"]["next_cursor"]
        assert cursor
        env.set_time(T6)  # moving clock must not change cursor cutoff
    assert pages == (total + 1) // 2
    assert [r["record_id"] for r in collected] == [r["record_id"] for r in full["records"]]

    # Invalid pagination / as_of inputs fail loudly, not silently.
    with pytest.raises(CreditHistoryValidationError):
        credit.build_credit_history("public", "user:subject", as_of=T3, limit=0)
    with pytest.raises(CreditHistoryValidationError):
        credit.build_credit_history("public", "user:subject", as_of=T3, limit=501)
    with pytest.raises(CreditHistoryValidationError):
        credit.build_credit_history("public", "user:subject", as_of=T3, cursor="not-a-cursor")
    with pytest.raises(CreditHistoryValidationError):
        credit.build_credit_history("public", "user:subject", as_of=T4, cursor=cursor or "x")
    with pytest.raises(CreditHistoryValidationError):
        credit.build_credit_history("public", "user:subject", as_of="not-a-time")
    with pytest.raises(CreditHistoryValidationError):
        credit.build_credit_history("", "user:subject", as_of=T3)

    # Read-only + zero adapter calls across public / self / operator / guarantee reads.
    assert query("public", "user:subject", as_of=T3, attestation=svc)["coverage"]["visible_record_count"] == 0
    assert query("user:mallory", "user:subject", as_of=T3, attestation=svc)["coverage"]["visible_record_count"] == 0
    _ = query("registry:default", "user:subject", as_of=T3, limit=500, attestation=svc)
    _ = query("registry:default", "registry:default", as_of=T3, limit=500, attestation=svc)
    _ = guarantee_disclosure("registry:default", "registry:default", as_of=T3, attestation=svc)
    _ = guarantee_disclosure("public", "user:subject", as_of=T3, attestation=svc)
    assert svc.adapter_call_count() == calls_before
    assert len(spy.calls) == calls_before
    assert db_fingerprint() == fingerprint_before

    # Reconnect (close and reopen SQLite connection) and read again: same result.
    close_connection(room)
    new_spy = SpyAdapter()
    svc2 = env.service(adapters={"offline:deterministic": new_spy})
    reconnected = query("user:subject", "user:subject", as_of=T3, limit=500, attestation=svc2)
    assert reconnected == full
    assert new_spy.calls == []

    # Concurrent readers on their own thread-local SQLite connections.
    def _worker(_index: int) -> str:
        room_id_var.set(room)
        try:
            result = credit.build_credit_history("user:subject", "user:subject", as_of=T3, limit=500, attestation=svc)
            return json.dumps(result, sort_keys=True, ensure_ascii=False)
        finally:
            close_connection(room)

    with ThreadPoolExecutor(max_workers=4) as pool:
        outputs = list(pool.map(_worker, range(4)))
    assert all(output == outputs[0] for output in outputs)
    assert json.loads(outputs[0])["coverage"]["visible_record_count"] == total
    assert svc.adapter_call_count() == calls_before
    assert db_fingerprint() == fingerprint_before


# ---------------------------------------------------------------------------
# 10. Company disclosures: approved public only; unapproved facts not leaked
# ---------------------------------------------------------------------------


def test_company_credit_history_uses_only_approved_public_disclosures(env):
    from credit_history_fixture import approve_disclosure_for, dt, record_company_fact_for

    env.new_room()
    seed_company("AAA")
    # Internal trusted fact recorded at 10:00; not approved/public yet.
    record_company_fact_for(
        event_id="fact:aaa:default-1", symbol="AAA", state="DEFAULTED",
        occurred_at=dt(T1), now=dt(T1), reason="missed coupon",
    )
    before = query("public", "company:AAA", as_of=T2, limit=500)
    self_before = query("company:AAA", "company:AAA", as_of=T2, limit=500)
    assert before["subject"]["kind"] == "company"
    assert before["subject"]["company_symbol"] == "AAA"
    assert before["coverage"]["visible_record_count"] == 0
    assert self_before["coverage"]["visible_record_count"] == 0  # even the company view has no internal facts here
    assert "DEFAULTED" not in blob(before)
    assert before["subject"]["company_state_public"]["status"] == "none_visible"

    # Approve the public projection at 11:00; disclosed_at = 11:00.
    approve_disclosure_for(event_id="fact:aaa:default-1", disclosed_at=dt(T2), now=dt(T2))
    before_disclosure = query("public", "company:AAA", as_of=T1_30, limit=500)
    at_disclosure = query("public", "company:AAA", as_of=T2_30, limit=500)
    assert before_disclosure["coverage"]["visible_record_count"] == 0
    assert "DEFAULTED" not in blob(before_disclosure)
    assert at_disclosure["coverage"]["visible_record_count"] == 1
    rec = records_of(at_disclosure, classification="public_company_disclosure")[0]
    assert rec["details"]["state"] == "DEFAULTED"
    assert rec["details"]["symbol"] == "AAA"
    assert rec["details"]["disclosed_at"] == T2
    assert rec["details"]["occurred_at"] == T1
    assert at_disclosure["subject"]["company_state_public"]["status"] == "known"
    assert at_disclosure["subject"]["company_state_public"]["state"] == "DEFAULTED"
    assert "unapproved_company_facts" in at_disclosure["coverage"]["sources_not_available_to_observer"]

    # A later internal EXITED fact that is NOT approved must not appear publicly
    # and must not change the public state.
    record_company_fact_for(
        event_id="fact:aaa:exit-1", symbol="AAA", state="EXITED",
        occurred_at=dt(T3), now=dt(T3), reason="private exit", source_type="CONFIRMED_WORLD_EVENT",
    )
    later_public = query("public", "company:AAA", as_of=T4, limit=500)
    assert later_public["coverage"]["visible_record_count"] == 1
    assert "EXITED" not in blob(later_public)
    assert later_public["subject"]["company_state_public"]["state"] == "DEFAULTED"
    assert_no_scoring(at_disclosure)


# ---------------------------------------------------------------------------
# 11. Cross-room isolation
# ---------------------------------------------------------------------------


def test_cross_room_isolation_does_not_leak_cases_or_public_claims(env):
    room_a = env.new_room(name="credit-room-a")
    svc_a = env.service()
    env.set_time(T1)
    case_id, claim_id, _ = open_exception_case(env, svc_a, request_key="room-a-case")
    svc_a.disclose_statement(claim_id=claim_id, actor_id="user:client", now=T2_10)

    room_b = env.new_room(name="credit-room-b")
    svc_b = env.service()
    with env.use(room_a):
        view_a = query("user:subject", "user:subject", as_of=T3, limit=500, attestation=svc_a)
        pub_a = query("public", "user:subject", as_of=T3, limit=500, attestation=svc_a)
    with env.use(room_b):
        view_b = query("user:subject", "user:subject", as_of=T3, limit=500, attestation=svc_b)
        pub_b = query("public", "user:subject", as_of=T3, limit=500, attestation=svc_b)
    assert room_a != room_b
    assert view_a["coverage"]["visible_record_count"] >= 2
    assert pub_a["coverage"]["visible_record_count"] == 1
    assert view_b["coverage"]["visible_record_count"] == 0
    assert pub_b["coverage"]["visible_record_count"] == 0
    assert case_id not in blob(view_b) and claim_id not in blob(pub_b)
    assert case_id in blob(view_a) and claim_id in blob(pub_a)
    assert view_b["view"]["public_only"] is False  # still the subject's own empty room view
    assert_no_scoring(view_b)
