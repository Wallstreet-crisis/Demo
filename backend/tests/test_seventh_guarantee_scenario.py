"""P6 experiment 2 — 《第七份担保》 end-to-end scenario over real services.

Design basis: 设计 18 E01 §7-§10 / E02; P6 实验二.  No scripted fake service, no
preset villain / guaranteed insolvency / guaranteed investigation success /
guaranteed public truth, and no direct writes to economic result tables.

The scenario uses the real isolated SQLite room, real attestation service,
real contract/ledger flows, real bond reservations/payouts, real credit-history
read model, real news deliveries/broadcast and real evidence packs/disclosures.
Every economic number asserted here is produced by those services; the fixture
only supplies opening endowments and drives real calls.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from attestation_fixture import SpyAdapter, env  # noqa: E402,F401

from credit_history_fixture import (  # noqa: E402
    T6,
    assert_no_scoring,
    blob,
    guarantee_disclosure,
    query,
    records_of,
)
from seventh_guarantee_fixture import (  # noqa: E402
    BANK,
    BOND_ACCOUNT,
    BOND_ENDOWMENT,
    BORROWER_A,
    BORROWER_B,
    BORROWER_C,
    BORROWER_D,
    B7_AMOUNT,
    B7_GUARANTEE_GRANTED,
    B7_GUARANTEE_REQUESTED,
    CREDITOR,
    ENTERPRISE,
    INFORMANT,
    INVESTIGATOR,
    INVESTOR,
    MALLORY,
    OPENING_CASH,
    OPERATING_ACCOUNT,
    OPERATOR_ID,
    REPORTER,
    REVIEWER_OPERATING,
    SERVICE_ID,
    SUPPLIER,
    T_AFTER,
    T_B4_CHALLENGE,
    T_B4_REVIEW,
    T_B56_CHALLENGE,
    T_B7_CHALLENGE,
    T_B7_DEADLINE,
    T_B7_TICK,
    T_B_PUBLIC,
    T_DEADLINE_TICK,
    T_INITIAL_TICK,
    T_PUBLIC_DISCLOSE,
    T_QUOTE,
    T_SUBMIT,
    build_seven_guarantee_world,
    cash,
    cash_rows,
    contract_status,
    create_loan_contract,
    event_count,
    find_item,
    guarantee_request,
    ledger_count,
    open_guarantee_case,
    register_guarantor,
    scenario_cash_total,
    seed_accounts,
    seeded_side_cash,
    settle_simple_contract,
    table_count,
)
from ifrontier.infra.sqlite.db import close_connection, get_connection  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.services.attestation_registry import (  # noqa: E402
    CHALLENGE_LATE,
    CHALLENGE_OPEN,
    CHALLENGE_OVERTURNED,
    CHALLENGE_UNDER_REVIEW,
    CLAIM_ACTIVE,
    CLAIM_SUPERSEDED,
    CONCLUSION_DEFAULT_PASS,
    CONCLUSION_FOUND,
    CONCLUSION_INCOMPLETE,
    CONCLUSION_NOT_FOUND,
    AttestationNotFoundError,
    AttestationStateError,
    ChallengeUnavailableError,
    ServiceUnavailableError,
)
from ifrontier.services.credit_history import (  # noqa: E402
    CreditHistoryNotFoundError,
    CreditHistoryService,
)
from ifrontier.services.contracts import ContractService  # noqa: E402


# ---------------------------------------------------------------------------
# Small local assertion helpers
# ---------------------------------------------------------------------------


def _ledger_net() -> float:
    return round(
        float(get_connection().execute("SELECT COALESCE(SUM(delta), 0) AS s FROM ledger_entries").fetchone()["s"]),
        6,
    )


def _bond_acct(view):
    shared = view["guarantees"]["shared_bond_account"]
    assert shared["status"] == "visible_to_operator", shared
    return shared["bond_accounts_as_of"][0]


def _reservation_states(view):
    return {
        item["case_id"]: item["state"]["status_as_of"]
        for item in _bond_acct(view)["reservations_as_of"]
    }


def _event_type_count(*aliases: str) -> int:
    marks = ",".join("?" for _ in aliases)
    return int(
        get_connection()
        .execute(f"SELECT COUNT(*) AS n FROM events WHERE event_type IN ({marks})", aliases)
        .fetchone()["n"]
    )


def _assert_conservation(w, *, expected_total: float = OPENING_CASH * 15) -> None:
    assert scenario_cash_total() == expected_total
    assert scenario_cash_total() == w["total_at_open"]
    assert seeded_side_cash() == w["seeded_cash"]
    assert _ledger_net() == 0.0
    rows = cash_rows()
    assert all(float(value) >= 0.0 for value in rows.values()), rows
    # case escrow accounts must be fully released/refunded at the end
    for account_id, value in rows.items():
        if account_id.startswith("attestation:case:") and account_id.endswith(":escrow"):
            assert value == 0.0, (account_id, value)


# ===========================================================================
# 1. All seven businesses complete normally — no preset failure
# ===========================================================================


def test_all_seven_businesses_complete_normally_and_bond_is_released(env):
    w = build_seven_guarantee_world(env, variant="normal")
    svc = w["svc"]
    contracts = w["contracts"]

    # --- no adapter work happened while NO_OBJECTION windows were idle ------
    assert svc.adapter_call_count() == 0
    deadline = w["reports"]["deadline"]
    b7_report = w["reports"]["b7"]
    assert deadline["errors"] == [] and b7_report["errors"] == []
    assert deadline["adapter_calls"] == 0 and b7_report["adapter_calls"] == 0
    assert len(deadline["no_objection_passes"]) == 6
    assert len(b7_report["no_objection_passes"]) == 1
    assert len(deadline["cases_closed"]) == 6
    assert len(b7_report["cases_closed"]) == 1
    assert deadline["challenges_reviewed"] == [] and b7_report["challenges_reviewed"] == []

    # --- every loan was really repaid; every case is DEFAULT_PASS + CLOSED ---
    for key in ("B1", "B2", "B3", "B4", "B5", "B6", "B7"):
        assert contract_status(contracts, w["loan_contract_ids"][key]) == "SETTLED", key
        case = svc.get_case(OPERATOR_ID, w["cases"][key])
        assert case["status"] == "CLOSED"
        assert case["guarantee_limit"] > 0
        assert case["guarantee_reserved"] == 0.0
        claims = svc.list_claims(OPERATOR_ID, w["cases"][key])
        assert len(claims) == 1
        claim = claims[0]
        assert claim["conclusion"] == CONCLUSION_DEFAULT_PASS
        assert claim["statement_kind"] == "NO_OBJECTION_PASS"
        assert claim["investigated"] is False
        assert claim["version"] == 1
    assert svc.get_case(OPERATOR_ID, w["cases"]["B7"])["guarantee_limit"] == B7_GUARANTEE_GRANTED
    b7_payments = svc.list_payments(observer_id=OPERATOR_ID, case_id=w["cases"]["B7"])
    assert {p["kind"] for p in b7_payments} == {"FEE_ESCROW", "FEE_RELEASE"}
    assert all(p["amount"] == 100.0 for p in b7_payments)
    assert not any(p["kind"] in {"GUARANTEE_PAYOUT", "REVIEW_FEE", "CLIENT_SHARE"} for p in b7_payments)

    # --- balances: only real service fees moved; principal returned --------
    rows = cash_rows()
    assert rows[BANK] == 99_900.0  # -100 fee; 5,000 loan repaid
    assert rows[CREDITOR] == 99_400.0  # -600 fees; 12,500 loans repaid
    assert rows[OPERATOR_ID] == 85_000.0  # 15,000 bond funding from own cash
    assert rows[INVESTOR] == 100_000.0 and rows[INVESTIGATOR] == 100_000.0
    assert rows[ENTERPRISE] == 100_000.0 and rows[SUPPLIER] == 100_000.0
    for borrower in (BORROWER_A, BORROWER_B, BORROWER_C, BORROWER_D):
        assert rows[borrower] == 100_000.0
    assert rows[BOND_ACCOUNT] == BOND_ENDOWMENT
    assert rows[OPERATING_ACCOUNT] == 700.0  # 7 x 100 fee released
    assert rows[REVIEWER_OPERATING] == 0.0  # no challenge review ran
    _assert_conservation(w)

    # --- operator credit history: all seven guarantees visible, all released -
    op = query(OPERATOR_ID, SERVICE_ID, as_of=T6, limit=500, attestation=svc)
    assert_no_scoring(op)
    assert op["summary"]["attestation"]["completed_cases"] == 7
    assert op["summary"]["attestation"]["statements_by_conclusion"] == {"DEFAULT_PASS": 7}
    assert op["summary"]["attestation"]["challenges_by_ruling"] == {}
    assert op["summary"]["attestation"]["judgment_overturned_by_review"] == 0
    reg = op["guarantees"]["layers"]["registered"]
    assert reg["status"] == "included" and len(reg["items"]) == 7
    assert reg["nominal_limit_sum_included_items"] == 15_000.0
    states = _reservation_states(op)
    assert set(states) == set(w["cases"].values())
    assert set(states.values()) == {"RELEASED"}
    acct = _bond_acct(op)
    assert acct["bonded_cash_as_of"] == 15_000.0
    assert acct["active_reserved_as_of"] == 0.0
    assert acct["available_as_of"] == 15_000.0
    assert acct["active_reservation_count"] == 0
    assert acct["independent_full_coverage_for_each_case"] is False
    assert any("not additive independent coverage" in c for c in acct["caveats"])
    assert op["guarantees"]["total_exposure"]["status"] == "unknown"
    assert not records_of(op, classification="guarantee_payout")
    assert len(records_of(op, classification="bond_released", category="guarantees")) == 7

    # --- public sees no private guarantee or bond data ----------------------
    pub = query("public", SERVICE_ID, as_of=T6, limit=500, attestation=svc)
    assert_no_scoring(pub)
    assert pub["coverage"]["visible_record_count"] == 0
    assert pub["guarantees"]["layers"]["registered"]["status"] == "not_visible_to_observer"
    assert pub["guarantees"]["layers"]["public_disclosure"]["status"] == "not_publicly_disclosed"
    assert pub["guarantees"]["layers"]["broadcast"]["status"] == "no_broadcast_record"
    assert pub["guarantees"]["total_exposure"]["status"] == "unknown"
    pub_blob = blob(pub)
    for secret in (
        BOND_ACCOUNT,
        w["cases"]["B1"],
        w["cases"]["B7"],
        "2500.0",
        "12500.0",
        "6000.0",
    ):
        assert secret not in pub_blob
    declared = pub["guarantees"]["declared_liability_limit"]
    assert len(declared) == 1 and declared[0]["liability_limit"] == 15_000.0
    assert declared[0]["status"] == "declared_at_as_of"
    assert "not total exposure" in declared[0]["caveat"]

    # --- bank (seventh client) sees only its own guarantee + public layer ---
    bank_view = query(BANK, SERVICE_ID, as_of=T6, limit=500, attestation=svc)
    assert_no_scoring(bank_view)
    bank_cases = records_of(bank_view, record_type="certification_case")
    assert {r["details"]["case_id"] for r in bank_cases} == {w["cases"]["B7"]}
    bank_items = bank_view["guarantees"]["layers"]["registered"]["items"]
    assert len(bank_items) == 1 and bank_items[0]["case_id"] == w["cases"]["B7"]
    assert bank_items[0]["subject_is_obligor"] is True
    assert bank_view["guarantees"]["shared_bond_account"]["status"] == "not_disclosed_to_observer"
    for key in ("B1", "B2", "B3", "B4", "B5", "B6"):
        assert w["cases"][key] not in blob(bank_view)
    assert BOND_ACCOUNT not in blob(bank_view)

    # --- enterprise self-view: its seventh loan was performed ----------------
    ent = query(ENTERPRISE, ENTERPRISE, as_of=T6, limit=500, attestation=svc)
    assert_no_scoring(ent)
    ent_contracts = records_of(ent, category="contracts")
    assert len(ent_contracts) == 1
    assert ent_contracts[0]["classification"] == "commitment_performed"
    assert ent_contracts[0]["details"]["contract_id"] == w["loan_contract_ids"]["B7"]
    assert ent_contracts[0]["details"]["status_as_of"] == "SETTLED"

    # --- cross-check: no challenge, no payout, no news broadcast anywhere ---
    assert table_count("news_ownership") == 0
    assert _event_type_count("attestation.challenge_submitted", "attestation.challenge_ruled") == 0
    assert _event_type_count("news.broadcasted", "EventType.NEWS_BROADCASTED") == 0
    assert _event_type_count("attestation.payment") >= 14  # 7 fee escrows + 7 releases


# ===========================================================================
# 2. Mixed outcomes: one trigger, two simultaneous triggers, degraded 7th,
#    shared bond, real balances, as_of capacity and partial-history views
# ===========================================================================


def test_mixed_outcomes_shared_bond_degraded_seventh_and_partial_views(env):
    w = build_seven_guarantee_world(env, variant="mixed")
    svc = w["svc"]
    contracts = w["contracts"]
    cases = w["cases"]
    claims = w["claims"]

    # --- adapter work: only 5 real investigations; idle ticks made none -----
    assert svc.adapter_call_count() == 5
    assert w["reports"]["initial"]["exception_reports"][0]["case_id"] == cases["B4"]
    assert w["reports"]["initial"]["adapter_calls"] == 1
    assert w["reports"]["b4_review"]["challenges_reviewed"][0]["ruling"] == CHALLENGE_OVERTURNED
    assert w["reports"]["b4_review"]["adapter_calls"] == 1
    assert len(w["reports"]["deadline"]["no_objection_passes"]) == 3
    assert len(w["reports"]["deadline"]["challenges_reviewed"]) == 2
    assert {i["ruling"] for i in w["reports"]["deadline"]["challenges_reviewed"]} == {CHALLENGE_OVERTURNED}
    assert len(w["reports"]["deadline"]["cases_closed"]) == 6
    assert w["reports"]["deadline"]["adapter_calls"] == 2
    assert w["reports"]["b7"]["challenges_reviewed"][0]["ruling"] == CHALLENGE_OVERTURNED
    assert len(w["reports"]["b7"]["cases_closed"]) == 1
    assert w["reports"]["b7"]["adapter_calls"] == 1
    for report in w["reports"].values():
        assert report["errors"] == []
    calls = svc.list_adapter_calls()
    assert len(calls) == 5 and all(c["outcome"] == "OK" for c in calls)
    assert svc.adapter_call_count(case_id=cases["B4"]) == 2
    assert svc.adapter_call_count(case_id=cases["B5"]) == 1
    assert svc.adapter_call_count(case_id=cases["B6"]) == 1
    assert svc.adapter_call_count(case_id=cases["B7"]) == 1
    for normal in ("B1", "B2", "B3"):
        assert svc.adapter_call_count(case_id=cases[normal]) == 0

    # --- loans: B1-B3 repaid by rules; B4-B7 defaulted on empty accounts ----
    for normal in ("B1", "B2", "B3"):
        assert contract_status(contracts, w["loan_contract_ids"][normal]) == "SETTLED"
    for defaulted in ("B4", "B5", "B6", "B7"):
        assert contract_status(contracts, w["loan_contract_ids"][defaulted]) == "DEFAULTED"
    default_events = _event_type_count("contract.defaulted", "EventType.CONTRACT_DEFAULTED")
    assert default_events == 4  # B4, B5, B6, B7 real rule defaults
    rule_events = _event_type_count("contract.rule_executed", "EventType.CONTRACT_RULE_EXECUTED")
    assert rule_events >= 10

    # --- B4 actual trigger: initial NOT_FOUND -> challenge -> correction FOUND
    b4_case = svc.get_case(OPERATOR_ID, cases["B4"])
    assert b4_case["status"] == "CLOSED"
    original = svc.get_claim(OPERATOR_ID, claims["B4_original"])
    correction = svc.get_claim(OPERATOR_ID, claims["B4"])
    assert original["conclusion"] == CONCLUSION_NOT_FOUND
    assert original["validity_status"] == CLAIM_SUPERSEDED
    assert original["superseded_by_claim_id"] == claims["B4"]
    assert correction["conclusion"] == CONCLUSION_FOUND
    assert correction["statement_kind"] == "CORRECTION"
    assert correction["version"] == 2
    assert correction["investigated"] is True
    b4_pays = {p["payment_key"]: p for p in svc.list_payments(observer_id=OPERATOR_ID, case_id=cases["B4"])}
    ch4 = w["challenges"]["b4"]["challenge_id"]
    assert set(b4_pays) == {
        f"case:{cases['B4']}:fee_escrow",
        f"case:{cases['B4']}:fee_release",
        f"challenge:{ch4}:deposit",
        f"challenge:{ch4}:deposit_refund",
        f"challenge:{ch4}:review_fee_service",
        f"challenge:{ch4}:guarantee_payout",
    }
    assert b4_pays[f"challenge:{ch4}:guarantee_payout"]["amount"] == 2_400.0
    assert b4_pays[f"challenge:{ch4}:guarantee_payout"]["to_account"] == CREDITOR
    assert b4_pays[f"challenge:{ch4}:review_fee_service"]["amount"] == 100.0
    assert b4_pays[f"challenge:{ch4}:deposit_refund"]["amount"] == 300.0
    ch4_view = svc.get_challenge(OPERATOR_ID, ch4)
    assert ch4_view["status"] == CHALLENGE_OVERTURNED and ch4_view["final"] is True
    assert ch4_view["deposit_status"] == "REFUNDED"
    assert ch4_view["ruling_detail"]["finance_settled"] is True
    assert ch4_view["ruling_detail"]["guarantee_consumed"] == 2_500.0
    assert ch4_view["ruling_detail"]["payout_amount"] == 2_400.0

    # --- B5/B6 simultaneous triggers: two reviews in one tick, shared bond --
    for key in ("B5", "B6"):
        review_claim = svc.get_claim(OPERATOR_ID, claims[key])
        assert review_claim["conclusion"] == CONCLUSION_FOUND
        assert review_claim["statement_kind"] == "OPINION"
        assert review_claim["issuer_id"] == "registry:review"
        assert review_claim["investigated"] is True
        assert review_claim["basis"]["basis"] == "independent_review"
        ch_id = w["challenges"][key.lower()]["challenge_id"]
        ch_view = svc.get_challenge(OPERATOR_ID, ch_id)
        assert ch_view["status"] == CHALLENGE_OVERTURNED and ch_view["final"] is True
        assert ch_view["deposit_status"] == "REFUNDED"
        assert ch_view["ruling_detail"]["finance_settled"] is True
        assert ch_view["ruling_detail"]["guarantee_consumed"] == 2_000.0
        assert ch_view["ruling_detail"]["payout_amount"] == 1_900.0
        pays = {p["payment_key"]: p for p in svc.list_payments(observer_id=OPERATOR_ID, case_id=cases[key])}
        assert pays[f"challenge:{ch_id}:guarantee_payout"]["to_account"] == CREDITOR
        assert pays[f"challenge:{ch_id}:guarantee_payout"]["amount"] == 1_900.0
        assert pays[f"challenge:{ch_id}:review_fee_service"]["amount"] == 100.0

    # --- timing / late filings: the same evidence only works inside a window -
    assert w["challenges"]["b5_replay"]["idempotent"] is True
    assert w["challenges"]["b5_replay"]["challenge_id"] == w["challenges"]["b5"]["challenge_id"]
    assert w["challenges"]["b5_late"]["status"] == CHALLENGE_LATE
    assert w["challenges"]["b5_late"]["deposit_amount"] == 0.0
    assert w["challenges"]["b5_late"]["deposit_paid"] is False
    late_b5_view = svc.get_challenge(OPERATOR_ID, w["challenges"]["b5_late"]["challenge_id"])
    assert late_b5_view["status"] == CHALLENGE_LATE and late_b5_view["deposit_paid"] is False
    assert late_b5_view["final"] is True
    # B's timely B5 filing still succeeded in the same 10:30 tick.
    assert svc.get_challenge(OPERATOR_ID, w["challenges"]["b5"]["challenge_id"])["status"] == CHALLENGE_OVERTURNED
    # The bank's 11:40 filing (deadline 11:39) is LATE even though B's timely
    # filing in the same case is reviewed and pays the bank at that same tick.
    assert w["challenges"]["b7_bank_late"]["status"] == CHALLENGE_LATE
    assert w["challenges"]["b7_bank_late"]["deposit_paid"] is False
    b7_late_view = svc.get_challenge(OPERATOR_ID, w["challenges"]["b7_bank_late"]["challenge_id"])
    assert b7_late_view["status"] == CHALLENGE_LATE and b7_late_view["deposit_amount"] == 0.0
    assert b7_late_view["ruling_detail"]["finance_settled"] is True
    # Closed cases reject further filings outright.
    for key in ("b7_bank", "b5_creditor"):
        assert w["closed_attempts"][key]["error_type"] == "AttestationStateError"
        assert "no longer accepts challenges" in w["closed_attempts"][key]["message"]
    assert svc.get_case(OPERATOR_ID, cases["B7"])["status"] == "CLOSED"
    assert contract_status(contracts, w["loan_contract_ids"]["B7"]) == "DEFAULTED"

    # --- seventh guarantee: refused at 5,000, degraded to available 2,500 ---
    b7 = w["b7"]
    assert b7["full_error"] is not None
    assert "available 2500.0, requested 5000.0" in b7["full_error"]
    assert "insufficient" in b7["full_error"]
    assert b7["full_withdrawn"]["status"] == "WITHDRAWN"
    assert b7["full_quote"]["quote_id"] != b7["degrade_quote"]["quote_id"]
    assert b7["offered"]["degraded"] is True
    assert b7["offered"]["status"] == "OFFERED"
    assert b7["quote_view"]["terms"]["guarantee_limit"] == B7_GUARANTEE_GRANTED
    assert b7["quote_view"]["pricing"]["degraded_from"] == B7_GUARANTEE_REQUESTED
    assert b7["quote_view"]["pricing"]["bond_available_at_offer"] == 2_500.0
    assert "degraded from 5000.0 to 2500.0" in b7["quote_view"]["pricing"]["degrade_note"]
    assert b7["accepted_replay"]["idempotent"] is True
    assert b7["accepted_replay"]["case_id"] == cases["B7"]
    b7_case = svc.get_case(OPERATOR_ID, cases["B7"])
    assert b7_case["guarantee_limit"] == 2_500.0
    assert b7_case["guarantee_reserved"] == 0.0
    # The 5,000 policy liability could never be sold: the degraded max service
    # liability had to fit in available 2,500 (payout 2,400 + review fee 100).
    assert B7_AMOUNT - B7_GUARANTEE_GRANTED == 2_500.0  # uncovered exposure, explicitly unknown
    b7_claim = svc.get_claim(OPERATOR_ID, claims["B7"])
    assert b7_claim["conclusion"] == CONCLUSION_FOUND
    assert b7_claim["issuer_id"] == "registry:review"
    b7_pays = {p["payment_key"]: p for p in svc.list_payments(observer_id=OPERATOR_ID, case_id=cases["B7"])}
    ch7 = w["challenges"]["b7"]["challenge_id"]
    assert b7_pays[f"challenge:{ch7}:guarantee_payout"]["amount"] == 2_400.0
    assert b7_pays[f"challenge:{ch7}:guarantee_payout"]["to_account"] == BANK
    assert b7_pays[f"challenge:{ch7}:deposit_refund"]["amount"] == 300.0
    assert b7_pays[f"challenge:{ch7}:review_fee_service"]["amount"] == 100.0
    b7_ch_view = svc.get_challenge(OPERATOR_ID, ch7)
    assert b7_ch_view["ruling_detail"]["guarantee_consumed"] == 2_500.0
    # The bank is the CLIENT: it paid 5,000, paid 100 fee, received 2,400.
    rows = cash_rows()
    assert rows[BANK] == 100_000.0 - 5_000.0 - 100.0 + 2_400.0
    assert rows[CREDITOR] == 98_900.0
    assert rows[OPERATOR_ID] == 85_000.0 - 1_500.0  # bond funding + confidential report
    assert rows[INVESTOR] == 100_000.0 - 1_200.0
    assert rows[INVESTIGATOR] == 100_000.0 + 200.0 + 1_200.0 + 1_500.0
    assert rows[ENTERPRISE] == 0.0
    assert rows[BORROWER_A] == 100_000.0 and rows[BORROWER_B] == 100_000.0
    assert rows[BORROWER_C] == 0.0 and rows[BORROWER_D] == 0.0
    assert rows[SUPPLIER] == 100_000.0 + 102_500.0 + 104_000.0 + 105_000.0
    assert rows[BOND_ACCOUNT] == 6_000.0
    assert rows[OPERATING_ACCOUNT] == 700.0
    assert rows[REVIEWER_OPERATING] == 400.0
    _assert_conservation(w)

    # --- shared bond, as_of capacity and no double-pledged full coverage ----
    op = query(OPERATOR_ID, SERVICE_ID, as_of=T6, limit=500, attestation=svc)
    assert_no_scoring(op)
    assert op["guarantees"]["layers"]["registered"]["status"] == "included"
    assert len(op["guarantees"]["layers"]["registered"]["items"]) == 7
    assert op["guarantees"]["layers"]["registered"]["nominal_limit_sum_included_items"] == 15_000.0
    acct = _bond_acct(op)
    assert acct["bonded_cash_as_of"] == 6_000.0
    assert acct["active_reserved_as_of"] == 0.0
    assert acct["available_as_of"] == 6_000.0
    assert acct["active_reservation_count"] == 0
    assert acct["shared_across_cases"] is True
    assert acct["independent_full_coverage_for_each_case"] is False
    assert any("bond account can pay only up to its available balance" in c for c in acct["caveats"])
    assert op["guarantees"]["total_exposure"]["status"] == "unknown"
    assert op["guarantees"]["total_exposure"]["registered_nominal_limits_are_not_total_exposure"] is True
    # Total real payouts from the shared bond: 2,500 + 2,000 + 2,000 + 2,500 = 9,000.
    assert 15_000.0 - 9_000.0 == 6_000.0
    # The four trigger reservations were each consumed exactly once, never
    # re-counted as independent full coverage for the other cases.
    consumed = records_of(op, classification="bond_consumed", category="guarantees")
    assert {r["details"]["case_id"] for r in consumed} == {
        cases["B4"], cases["B5"], cases["B6"], cases["B7"]
    }
    assert len(consumed) == 4
    consumed_by_case = {
        r["details"]["case_id"]: (r["details"]["state_as_of"]["consumed_as_of"], r["details"]["state_as_of"]["released_as_of"])
        for r in consumed
    }
    assert consumed_by_case[cases["B4"]] == (2_500.0, 0.0)
    assert consumed_by_case[cases["B5"]] == (2_000.0, 0.0)
    assert consumed_by_case[cases["B6"]] == (2_000.0, 0.0)
    assert consumed_by_case[cases["B7"]] == (2_500.0, 0.0)
    released = records_of(op, classification="bond_released", category="guarantees")
    assert {r["details"]["case_id"] for r in released} == {cases["B1"], cases["B2"], cases["B3"]}
    assert all(r["details"]["state_as_of"]["released_as_of"] == 2_000.0 for r in released)

    def bond_at(cutoff: str):
        view = query(OPERATOR_ID, SERVICE_ID, as_of=cutoff, limit=500, attestation=svc)
        return view, _bond_acct(view)

    # before the seventh sale: six cases, 12,500 reserved, 2,500 available
    early, early_acct = bond_at(T_QUOTE)
    early_cases = records_of(early, record_type="certification_case")
    assert len(early_cases) == 6
    assert cases["B7"] not in blob(early)
    assert B7_GUARANTEE_REQUESTED == 5_000.0
    assert early_acct["bonded_cash_as_of"] == 15_000.0
    assert early_acct["active_reserved_as_of"] == 12_500.0
    assert early_acct["available_as_of"] == 2_500.0
    assert early_acct["active_reservation_count"] == 6
    # after the seventh acceptance: all 15,000 is reserved, 0 available
    after_sale, sale_acct = bond_at("2026-12-17T09:08:00+00:00")
    assert len(records_of(after_sale, record_type="certification_case")) == 7
    assert sale_acct["active_reserved_as_of"] == 15_000.0
    assert sale_acct["available_as_of"] == 0.0
    # just before the 09:20 B4 review: all 15,000 still reserved
    before_b4, before_b4_acct = bond_at("2026-12-17T09:19:00+00:00")
    assert before_b4_acct["bonded_cash_as_of"] == 15_000.0
    assert before_b4_acct["active_reserved_as_of"] == 15_000.0
    assert before_b4_acct["available_as_of"] == 0.0
    # B4 case is visible at 09:19; its reservation is still ACTIVE.
    assert any(
        it["case_id"] == cases["B4"] and it["reservation"]["status_as_of"] == "ACTIVE"
        for it in before_b4["guarantees"]["layers"]["registered"]["items"]
    )
    # the 09:20 view already reconstructs the B4 payout, without future leak
    at_b4_review, b4_review_acct = bond_at(T_B4_REVIEW)
    assert b4_review_acct["bonded_cash_as_of"] == 12_500.0
    assert b4_review_acct["active_reserved_as_of"] == 12_500.0
    assert b4_review_acct["available_as_of"] == 0.0
    b4_item = next(
        r for r in at_b4_review["guarantees"]["layers"]["registered"]["items"] if r["case_id"] == cases["B4"]
    )
    assert b4_item["reservation"]["status_as_of"] == "CONSUMED"
    assert b4_item["reservation"]["consumed_as_of"] == 2_500.0
    # just before the 10:30 deadline tick: B5/B6 challenges pending; no payout yet
    before_tick, before_tick_acct = bond_at("2026-12-17T10:29:00+00:00")
    assert before_tick_acct["bonded_cash_as_of"] == 12_500.0
    assert before_tick_acct["active_reserved_as_of"] == 12_500.0
    assert len(records_of(before_tick, classification="challenge_pending")) == 2
    assert len(records_of(before_tick, classification="guarantee_payout")) == 1  # only B4 so far
    consumed_before = {
        r["details"]["case_id"]
        for r in records_of(before_tick, classification="bond_consumed", category="guarantees")
    }
    assert consumed_before == {cases["B4"]}
    # at/after the 10:30 tick: B5/B6 paid, reservations closed, B7 still active
    after_tick, after_tick_acct = bond_at(T_DEADLINE_TICK)
    assert after_tick_acct["bonded_cash_as_of"] == 8_500.0
    assert after_tick_acct["active_reserved_as_of"] == 2_500.0
    assert after_tick_acct["available_as_of"] == 6_000.0
    assert after_tick_acct["active_reservation_count"] == 1
    assert _reservation_states(after_tick) == {
        cases["B1"]: "RELEASED",
        cases["B2"]: "RELEASED",
        cases["B3"]: "RELEASED",
        cases["B4"]: "CONSUMED",
        cases["B5"]: "CONSUMED",
        cases["B6"]: "CONSUMED",
        cases["B7"]: "ACTIVE",
    }
    payouts_after_tick = records_of(after_tick, classification="guarantee_payout")
    assert len(payouts_after_tick) == 3
    assert {r["details"]["amount"] for r in payouts_after_tick} == {2_400.0, 1_900.0}
    assert after_tick["summary"]["attestation"]["challenges_by_ruling"].get("OVERTURNED") == 3
    # B7 pending at 11:39; paid and consumed at 11:40
    before_b7, before_b7_acct = bond_at(T_B7_DEADLINE)
    assert before_b7_acct["bonded_cash_as_of"] == 8_500.0
    assert before_b7_acct["active_reserved_as_of"] == 2_500.0
    assert _reservation_states(before_b7)[cases["B7"]] == "ACTIVE"
    assert len(records_of(before_b7, classification="guarantee_payout")) == 3
    assert len(records_of(before_b7, classification="challenge_pending")) == 1
    at_b7, at_b7_acct = bond_at(T_B7_TICK)
    assert at_b7_acct["bonded_cash_as_of"] == 6_000.0
    assert at_b7_acct["active_reserved_as_of"] == 0.0
    assert at_b7_acct["available_as_of"] == 6_000.0
    assert _reservation_states(at_b7)[cases["B7"]] == "CONSUMED"
    assert len(records_of(at_b7, classification="guarantee_payout")) == 4
    # later reads never re-write the earlier 09:05 view
    early_again, early_again_acct = bond_at(T_QUOTE)
    assert early_again_acct["bonded_cash_as_of"] == 15_000.0
    assert early_again_acct["active_reserved_as_of"] == 12_500.0
    assert cases["B7"] not in blob(early_again)

    # --- bank's extra verification: public vs entitled vs full internal ------
    pub_before = query("public", SERVICE_ID, as_of="2026-12-17T10:34:00+00:00", limit=500, attestation=svc)
    assert pub_before["coverage"]["visible_record_count"] == 0
    pub = query("public", SERVICE_ID, as_of=T6, limit=500, attestation=svc)
    assert_no_scoring(pub)
    assert pub["coverage"]["visible_record_count"] == 3
    assert pub["summary"]["attestation"]["statements_by_conclusion"] == {"DEFAULT_PASS": 3}
    assert pub["summary"]["attestation"]["judgment_overturned_by_review"] == 0
    assert pub["summary"]["attestation"]["challenges_by_ruling"] == {}
    assert {r["classification"] for r in records_of(pub, category="statements")} == {"procedural_default_pass"}
    assert len(records_of(pub, classification="statement_found_in_scope")) == 0
    for secret in (
        cases["B4"], cases["B5"], cases["B6"], cases["B7"],
        claims["B4"], claims["B5"], claims["B6"], claims["B7"],
        BOND_ACCOUNT, ENTERPRISE, INVESTIGATOR,
    ):
        assert secret not in blob(pub)
    assert pub["guarantees"]["layers"]["registered"]["status"] == "not_visible_to_observer"
    assert pub["guarantees"]["layers"]["public_disclosure"]["status"] == "not_publicly_disclosed"
    assert pub["guarantees"]["layers"]["broadcast"]["status"] == "no_broadcast_record"
    assert pub["guarantees"]["total_exposure"]["status"] == "unknown"
    assert pub["coverage"]["complete"] is False
    # Public record only covers 3 of 7 cases: absence is not proof of no risk.
    pub_borrower_a = query("public", BORROWER_A, as_of=T6, limit=500, attestation=svc)
    pub_borrower_b = query("public", BORROWER_B, as_of=T6, limit=500, attestation=svc)
    assert pub_borrower_a["coverage"]["visible_record_count"] == 2
    assert pub_borrower_b["coverage"]["visible_record_count"] == 1
    for clean in (BORROWER_C, BORROWER_D, ENTERPRISE):
        view = query("public", clean, as_of=T6, limit=500, attestation=svc)
        assert view["coverage"]["visible_record_count"] == 0
        assert view["coverage"]["complete"] is False

    # Bank is observer-entitled only for its own seventh case (+ public layer).
    bank_guarantor = query(BANK, SERVICE_ID, as_of=T6, limit=500, attestation=svc)
    assert_no_scoring(bank_guarantor)
    bank_case_records = records_of(bank_guarantor, record_type="certification_case")
    assert {r["details"]["case_id"] for r in bank_case_records} == {cases["B7"]}
    bank_items = bank_guarantor["guarantees"]["layers"]["registered"]["items"]
    assert len(bank_items) == 1 and bank_items[0]["case_id"] == cases["B7"]
    assert bank_items[0]["guarantee_limit"] == 2_500.0
    assert bank_guarantor["guarantees"]["shared_bond_account"]["status"] == "not_disclosed_to_observer"
    # Case B7's own payment legs legitimately name the bond account as payer of
    # its review fee/payout, but the aggregate balance/reservation state is not
    # disclosed; no prior-case bond leg is visible to the bank.
    assert "bonded_cash_as_of" not in blob(bank_guarantor)
    assert "active_reserved_as_of" not in blob(bank_guarantor)
    assert "reservations_as_of" not in blob(bank_guarantor)
    # Publicly disclosed B1-B3 records are visible to everyone (their case ids
    # appear in the public projection); only the private prior cases stay hidden.
    for public_key in ("B1", "B2", "B3"):
        assert cases[public_key] in blob(bank_guarantor)
    for secret in (
        cases["B4"], cases["B5"], cases["B6"],
        claims["B4"], claims["B5"], claims["B6"],
    ):
        assert secret not in blob(bank_guarantor)
    assert claims["B7"] in blob(bank_guarantor)
    assert bank_guarantor["summary"]["attestation"]["statements_by_conclusion"] == {
        "DEFAULT_PASS": 3,
        "FOUND": 1,
    }
    assert bank_guarantor["summary"]["attestation"]["challenges_by_ruling"] == {
        "LATE": 1,
        "OVERTURNED": 1,
    }
    # Bank's view of the financing enterprise: seventh case + its loan only.
    bank_enterprise = query(BANK, ENTERPRISE, as_of=T6, limit=500, attestation=svc)
    assert_no_scoring(bank_enterprise)
    assert {r["details"]["case_id"] for r in records_of(bank_enterprise, record_type="certification_case")} == {
        cases["B7"]
    }
    bank_contracts = records_of(bank_enterprise, category="contracts")
    assert len(bank_contracts) == 1
    bank_contract = bank_contracts[0]
    assert bank_contract["details"]["contract_id"] == w["loan_contract_ids"]["B7"]
    assert bank_contract["classification"] == "commitment_not_honored"
    assert bank_contract["details"]["status_as_of"] == "DEFAULTED"
    bank_cause = bank_contract["details"]["cause"]
    assert bank_cause["classification"] == "cause_not_disclosed"
    assert bank_cause["status"] == "insufficient_permission"
    assert bank_cause["disclosed_causes"] == []
    assert bank_cause["undisclosed_non_ok_count"] == 1
    assert "insufficient_cash" not in blob(bank_contract)
    assert "user:enterprise" not in blob(bank_cause.get("disclosed_causes"))

    # Enterprise itself can read its own empty account: real cause is exposed.
    ent = query(ENTERPRISE, ENTERPRISE, as_of=T6, limit=500, attestation=svc)
    assert_no_scoring(ent)
    ent_contract = next(
        r for r in records_of(ent, category="contracts") if r["details"]["contract_id"] == w["loan_contract_ids"]["B7"]
    )
    assert ent_contract["classification"] == "commitment_not_honored"
    assert ent_contract["details"]["status_as_of"] == "DEFAULTED"
    ent_cause = ent_contract["details"]["cause"]
    assert ent_cause["classification"] == "actual_funds_insufficient"
    assert ent_cause["status"] == "recorded"
    assert ent_cause["disclosed_causes"][0]["reason"] == "insufficient_cash"
    assert ent_cause["disclosed_causes"][0]["required"] == 5_000.0
    assert ent_cause["disclosed_causes"][0]["available"] == 0.0
    # The seventh case in enterprise's own view: FOUND, not public.
    ent_found = records_of(ent, classification="statement_found_in_scope")
    assert any(r["details"]["claim_id"] == claims["B7"] for r in ent_found)

    # Explicit guarantee disclosure: full operator sees all 7, bank only its own,
    # unauthorised requests for prior cases get one generic denial.
    op_disc = guarantee_disclosure(OPERATOR_ID, SERVICE_ID, as_of=T6, attestation=svc)
    assert op_disc["selection"]["mode"] == "ALL_READABLE_FOR_SUBJECT"
    assert len(op_disc["selection"]["included_case_ids"]) == 7
    bank_disc = guarantee_disclosure(BANK, SERVICE_ID, as_of=T6, attestation=svc)
    assert bank_disc["selection"]["mode"] == "ALL_READABLE_FOR_SUBJECT"
    assert bank_disc["selection"]["included_case_ids"] == [cases["B7"]]
    assert cases["B1"] not in blob(bank_disc)
    with pytest.raises(CreditHistoryNotFoundError) as exc:
        guarantee_disclosure(BANK, SERVICE_ID, case_ids=[cases["B1"]], as_of=T6, attestation=svc)
    assert str(exc.value) == "credit history resource not found or not accessible"
    with pytest.raises(CreditHistoryNotFoundError):
        guarantee_disclosure(MALLORY, SERVICE_ID, case_ids=[cases["B5"]], as_of=T6, attestation=svc)

    # Service registry exposes aggregate bond coverage only — never case detail.
    profile = svc.get_service(SERVICE_ID)
    assert profile["bond"] == {
        "bond_account": BOND_ACCOUNT,
        "bonded_cash": 6_000.0,
        "reserved": 0.0,
        "available": 6_000.0,
    }
    assert cases["B1"] not in blob(profile) and cases["B7"] not in blob(profile)
    assert "user:borrower_c" not in blob(profile)

    # Guarantor's attempted unilateral disclosure of B4 correction is denied
    # (policy public_disclosure_allowed=False; not the client) and leaves state.
    refusal = w["disclosure"]["guarantor_disclosure_refusal"]
    assert refusal is not None and refusal["error_type"] == "AttestationNotFoundError"
    assert "not accessible" in refusal["message"] or "not found" in refusal["message"]
    with pytest.raises(AttestationNotFoundError):
        svc.get_claim("public", claims["B4"])
    pub_after_refusal = query("public", SERVICE_ID, as_of=T6, limit=500, attestation=svc)
    assert pub_after_refusal["coverage"]["visible_record_count"] == 3
    assert claims["B4"] not in blob(pub_after_refusal)
    assert claims["B7"] not in blob(pub_after_refusal)
    # Only three true no-violation passes are public; public disclosure timing
    # is exact and later actions never back-fill the earlier cutoff.
    pub_before_disclose = query("public", SERVICE_ID, as_of="2026-12-17T10:34:59+00:00", limit=500, attestation=svc)
    assert pub_before_disclose["coverage"]["visible_record_count"] == 0
    pub_at_disclose = query("public", SERVICE_ID, as_of=T_PUBLIC_DISCLOSE, limit=500, attestation=svc)
    assert pub_at_disclose["coverage"]["visible_record_count"] == 3
    assert w["disclosure"]["disclosures"]["B1"]["visibility"] == "PUBLIC"
    assert w["disclosure"]["b1_replay"]["idempotent"] is True

    # --- correction / challenge as_of: old cutoff sees no future ruling ------
    before_b4 = query(OPERATOR_ID, SERVICE_ID, as_of="2026-12-17T09:19:00+00:00", limit=500, attestation=svc)
    assert cases["B4"] in blob(before_b4)
    assert before_b4["summary"]["attestation"]["statements_by_conclusion"] == {"NOT_FOUND": 1}
    assert not records_of(before_b4, classification="judgment_overturned_by_review")
    at_b4 = query(OPERATOR_ID, SERVICE_ID, as_of=T_B4_REVIEW, limit=500, attestation=svc)
    assert at_b4["summary"]["attestation"]["statements_by_conclusion"] == {"FOUND": 1, "NOT_FOUND": 1}
    assert len(records_of(at_b4, classification="judgment_overturned_by_review")) == 1
    # Full internal trusted path sees the complete picture (7 cases, 4 triggers).
    internal = CreditHistoryService(svc).get_credit_history(
        None, SERVICE_ID, as_of=T6, limit=500
    )
    assert internal["view"]["scope"] == "INTERNAL"
    assert internal["summary"]["attestation"]["completed_cases"] == 7
    assert internal["summary"]["attestation"]["statements_by_conclusion"] == {
        "DEFAULT_PASS": 3,
        "FOUND": 4,
        "NOT_FOUND": 1,
    }
    assert internal["summary"]["attestation"]["challenges_by_ruling"] == {"LATE": 2, "OVERTURNED": 4}
    assert internal["summary"]["attestation"]["judgment_overturned_by_review"] == 1
    assert len(internal["guarantees"]["layers"]["registered"]["items"]) == 7

    # --- no unified score / motive / fraud label anywhere --------------------
    for view in (op, pub, bank_guarantor, bank_enterprise, ent, internal):
        assert_no_scoring(view)
    for view in (op, pub, bank_guarantor, internal):
        intent = next(u for u in view["unknowns"] if u["id"] == "intent_or_motive")
        assert intent["status"] == "not_determined"
        assert "not infer" in intent["note"].lower() or "not inferred" in intent["note"].lower()
        total = next(u for u in view["unknowns"] if u["id"] == "total_exposure")
        assert total["status"] == "unknown"

    # --- read-only: credit history queries called the adapter zero times -----
    calls_before = svc.adapter_call_count()
    _ = query(OPERATOR_ID, SERVICE_ID, as_of=T6, limit=50, attestation=svc)
    _ = query("public", BORROWER_C, as_of=T6, limit=50, attestation=svc)
    assert svc.adapter_call_count() == calls_before


def test_public_observer_with_explicit_case_ids_is_generic_denial(env):
    """Guarantee selection by a public observer is denied like an unauthorised id."""
    w = build_seven_guarantee_world(env, variant="normal")
    with pytest.raises(CreditHistoryNotFoundError) as exc:
        guarantee_disclosure("public", SERVICE_ID, case_ids=[w["cases"]["B7"]], as_of=T6, attestation=w["svc"])
    assert str(exc.value) == "credit history resource not found or not accessible"
    with pytest.raises(CreditHistoryNotFoundError):
        guarantee_disclosure("public", SERVICE_ID, case_ids=["missing-case-id"], as_of=T6, attestation=w["svc"])


