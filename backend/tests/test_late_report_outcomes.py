"""P6 experiment 1 (continued): outcomes E/F.

Same real-service world as ``test_late_report_scenario.py`` (see
``late_report_fixture.py``); this module covers:

* E  insufficient / rejected challenges (no automatic punishment of B beyond
     the agreed deposit split, no false payout, no 5,000,000 payment);
* F  C exits / D is unavailable (MISSING_REPORT, INCOMPLETE, NO_REVIEW; no
     finding against 乙 or C; bounded freeze with refund/release).

G and the cross-cutting checks (opt-in validation, adapter retry/restart,
injected text/output) live in ``test_late_report_crosscutting.py``.
"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest

from late_report_fixture import (  # noqa: E402
    B,
    BASE_CASH,
    BOND_CASH,
    BREACH_AMOUNT,
    CHALLENGE_DEPOSIT,
    CHALLENGE_WINDOW,
    CHAT_INTRO_FEE,
    C,
    C_BOND,
    C_OPERATING,
    CERT_FEE,
    D,
    D0,
    D1,
    D2,
    D3,
    D5,
    D30,
    D60,
    D61,
    D100,
    D180,
    D190,
    D200,
    D200_1,
    D201,
    D210,
    D211,
    D_OPERATING,
    GUARANTEE_LIMIT,
    INSUFFICIENT_FEE,
    JIA,
    OUTSIDER,
    OVERTURN_CLIENT_SHARE,
    OVERTURN_PAYOUT,
    OVERTURN_SERVICE_FEE,
    PERIOD_TICKS,
    PUBLIC,
    RESPONSIBILITY,
    RETAINER_FEE,
    REWARD_AMOUNT,
    TARGET_PERIOD,
    TRAINING_FEE,
    UPHOLD_FORFEIT,
    UPHOLD_REVIEW_FEE,
    YI,
    assert_neutral_credit,
    binding_for_period,
    blob,
    build_monitoring_world,
    challenge_policy,
    create_bound_contract,
    credit_history,
    credit_records,
    day,
    env,  # noqa: F401 - pytest fixture
    event_count,
    event_id,
    issue_periodic_reports,
    ledger_count,
    ledger_for_event,
    ledger_rows,
    monitoring_request,
    open_case_for,
    pay_once,
    payments_by_key,
    reservation,
    rule_events,
    run_bound_contract,
    settlement_ledger,
    setup_room,
    submit_neutral_material,
    submit_pack,
    table_count,
    texts,
)

from attestation_fixture import MaliciousAdapter, SpyAdapter  # noqa: E402
from ifrontier.infra.sqlite.db import close_connection, get_connection  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.services import attestation_adapters as adapters_module  # noqa: E402
from ifrontier.services.attestation_registry import (  # noqa: E402
    AttestationNotFoundError,
    AttestationValidationError,
    CHALLENGE_LATE,
    CHALLENGE_INSUFFICIENT,
    CHALLENGE_NO_REVIEW,
    CHALLENGE_OPEN,
    CHALLENGE_OVERTURNED,
    CHALLENGE_UNDER_REVIEW,
    CHALLENGE_UPHELD,
    CLAIM_ACTIVE,
    CLAIM_SUPERSEDED,
    CONCLUSION_DEFAULT_PASS,
    CONCLUSION_FOUND,
    CONCLUSION_INCOMPLETE,
    CONCLUSION_INSUFFICIENT,
    CONCLUSION_NO_REPORT,
    CONCLUSION_NOT_FOUND,
    ChallengeUnavailableError,
)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _run_all(world, now):
    events = {}
    for role in ("breach_fixed", "breach_follow", "reward_follow"):
        if role not in world.contracts_by_role:
            continue
        actor = YI if role.startswith("breach") else JIA
        events[role] = run_bound_contract(world, role, actor_id=actor, now=now)
    return events


def _assert_rule(event, *, executed, value):
    assert event["executed"] is executed, event
    assert event["condition_evidence"]["result"] is executed
    assert event["condition_evidence"]["reads"][0]["value"] == value
    assert set(event["condition_evidence"]["reads"][0]) == {"ref", "value"}


def _assert_no_motive_or_fraud_label(value):
    text = blob(value)
    for forbidden in ("FRAUDSTER", "DISHONEST", "INTENTIONAL_DECEPTION", "欺诈", "恶意", "动机"):
        assert forbidden not in text, forbidden


def _zero_rule_overrides(*, deposit=0.0, max_challenges=1, payout=0.0, client_share=0.0, service_fee=0.0):
    return {
        "max_challenges": max_challenges,
        "deposit": deposit,
        "on_uphold": {
            "review_fee": 0.0,
            "review_fee_payer": "CHALLENGER",
            "forfeit_to_service": 0.0,
        },
        "on_overturn": {
            "review_fee": service_fee,
            "review_fee_payer": "SERVICE",
            "payout_amount": payout,
            "payout_to": "CHALLENGER",
            "client_share": client_share,
        },
        "on_insufficient": {"review_fee": 0.0, "review_fee_payer": "SPLIT"},
    }


def _file_direct_late_challenge(world, *, materials, grounds, request_key="late-direct"):
    att = world.attv
    world.set_time(D200)
    filed = att.submit_challenge(
        case_id=world.case_id,
        challenger_id=B,
        claim_id=world.p1_claim_id,
        grounds=grounds,
        materials=list(materials),
        request_key=request_key,
        now=D200,
    )
    return filed


# ---------------------------------------------------------------------------
# E1. Insufficient material: split agreed fee, no correction, no false payout
# ---------------------------------------------------------------------------


def test_e1_insufficient_material_splits_fee_without_fault_or_payout(env):
    world = build_monitoring_world(
        env,
        track="RESPONSIBILITY",
        with_news=False,
        name="late-report-e1",
    )
    att = world.attv
    case_id = world.case_id
    p1 = world.p1_claim_id
    # No news pack in E: 乙 still paid B the real 50,000 training receipt, but
    # there is no chat-intro fee and no pack, so B starts at 500,000 + 50,000.
    assert world.cash(JIA) == BASE_CASH[JIA] - RETAINER_FEE - CERT_FEE
    assert world.cash(YI) == BASE_CASH[YI] + RETAINER_FEE - TRAINING_FEE
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE
    assert world.cash(C_BOND) == BOND_CASH and world.cash(C_OPERATING) == CERT_FEE
    before_contracts = _run_all(world, D180)
    for role in ("breach_fixed", "breach_follow", "reward_follow"):
        _assert_rule(before_contracts[role], executed=False, value="NOT_ACCEPTED")

    filed = _file_direct_late_challenge(
        world,
        materials=[
            {
                "title": "迟到的线索（未核实）",
                "text": "只有未核实的匿名传闻与推断，无法确认培训的性质与课程内容。",
                "content": {"signals": ["unclear"]},
            }
        ],
        grounds="迟到的举报：目前只有未核实线索，请复核是否足以认定。",
        request_key="e1-challenge",
    )
    challenge_id = filed["challenge_id"]
    assert filed["status"] == CHALLENGE_OPEN
    assert filed["late_evidence"] is True and filed["track"] == "RESPONSIBILITY"
    assert filed["deposit_paid"] is True
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHALLENGE_DEPOSIT
    escrow = att.get_case(JIA, case_id)["escrow_account"]
    assert world.cash(escrow) == CHALLENGE_DEPOSIT
    assert att.adapter_call_count(case_id=case_id) == 6

    reviewed = att.review_challenge(challenge_id, actor_id=D, now=D200_1)
    assert reviewed["ruling"] == CHALLENGE_INSUFFICIENT and reviewed["final"] is True
    assert reviewed["claim_id"] is None
    assert att.adapter_call_count(case_id=case_id) == 7
    ch = att.get_challenge(JIA, challenge_id)
    assert ch["status"] == CHALLENGE_INSUFFICIENT and ch["final"] is True
    assert ch["deposit_status"] == "PARTIAL"
    detail = ch["ruling_detail"]
    assert detail["finance_settled"] is True
    assert detail["finance_outcome"] == CHALLENGE_INSUFFICIENT
    assert detail["late_evidence"] is True and detail["track"] == "RESPONSIBILITY"
    assert detail["guarantee_consumed"] == INSUFFICIENT_FEE / 2.0
    assert detail["review_fee"] == INSUFFICIENT_FEE
    assert detail["payout_amount"] == 0.0

    # The original p1 report stands; no correction; B loses only the agreed
    # challenger half of the split review fee; C pays only its agreed half.
    assert [c["claim_id"] for c in att.list_claims(JIA, case_id, as_of=D200_1)] == [
        world.claim_ids[p] for p in range(6)
    ]
    assert att.get_claim(JIA, p1, as_of=D200_1)["validity_status"] == CLAIM_ACTIVE
    assert att.get_claim(JIA, p1, as_of=D200_1)["conclusion"] == CONCLUSION_NOT_FOUND
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - INSUFFICIENT_FEE / 2.0
    assert world.cash(C_BOND) == BOND_CASH - INSUFFICIENT_FEE / 2.0
    assert world.cash(D_OPERATING) == INSUFFICIENT_FEE
    assert world.cash(C_OPERATING) == CERT_FEE
    assert world.cash(JIA) == BASE_CASH[JIA] - RETAINER_FEE - CERT_FEE
    assert world.cash(YI) == BASE_CASH[YI] + RETAINER_FEE - TRAINING_FEE
    assert world.cash(escrow) == 0.0
    pays = payments_by_key(att, case_id)
    assert set(pays) == {
        f"case:{case_id}:fee_escrow",
        f"case:{case_id}:fee_release",
        f"challenge:{challenge_id}:deposit",
        f"challenge:{challenge_id}:review_fee_challenger",
        f"challenge:{challenge_id}:review_fee_service",
        f"challenge:{challenge_id}:deposit_refund",
    }
    assert pays[f"challenge:{challenge_id}:review_fee_challenger"]["amount"] == INSUFFICIENT_FEE / 2.0
    assert pays[f"challenge:{challenge_id}:review_fee_challenger"]["to_account"] == D_OPERATING
    assert pays[f"challenge:{challenge_id}:review_fee_service"]["amount"] == INSUFFICIENT_FEE / 2.0
    assert pays[f"challenge:{challenge_id}:review_fee_service"]["from_account"] == C_BOND
    assert pays[f"challenge:{challenge_id}:deposit_refund"]["amount"] == CHALLENGE_DEPOSIT - INSUFFICIENT_FEE / 2.0
    res = reservation(case_id)
    assert res["status"] == "CONSUMED"
    assert res["consumed_amount"] == INSUFFICIENT_FEE / 2.0
    assert res["released_amount"] == GUARANTEE_LIMIT - INSUFFICIENT_FEE / 2.0
    assert att.get_case(JIA, case_id)["guarantee_reserved"] == 0.0
    assert "payout" not in " ".join(pays)

    # No 乙 breach payment and no B reward; the evidence shortfall does not
    # become a finding against 乙 or a windfall for B.
    after_contracts = _run_all(world, D200_1)
    for role in ("breach_fixed", "breach_follow", "reward_follow"):
        _assert_rule(after_contracts[role], executed=False, value="NOT_ACCEPTED")
    assert world.cash(JIA) == BASE_CASH[JIA] - RETAINER_FEE - CERT_FEE
    assert world.cash(YI) == BASE_CASH[YI] + RETAINER_FEE - TRAINING_FEE
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - INSUFFICIENT_FEE / 2.0

    # Evidence sufficiency is not intent: no fraud/motive classification and
    # no automatic penalty beyond the accepted split fee.
    history = credit_history(att, YI, YI, as_of=D201)
    assert history["summary"]["attestation"]["statements_by_conclusion"] == {"NOT_FOUND": 6}
    assert history["summary"]["attestation"]["challenges_by_ruling"] == {"INSUFFICIENT_MATERIAL": 1}
    assert history["summary"]["attestation"]["judgment_overturned_by_review"] == 0
    assert_neutral_credit(history)
    _assert_no_motive_or_fraud_label(history)
    _assert_no_motive_or_fraud_label(ch)
    assert challenge_id in blob(history)
    assert credit_records(history, classification="guarantee_payout") == []

    # Replay is inert.
    before = (ledger_count(), world.cash(B), world.cash(C_BOND), len(pays))
    replay = att.tick(now=D200_1)
    assert replay["adapter_calls"] == 0 and replay["challenges_reviewed"] == []
    assert (ledger_count(), world.cash(B), world.cash(C_BOND), len(payments_by_key(att, case_id))) == before


# ---------------------------------------------------------------------------
# E2. Rejected challenge (UPHELD): agreed deposit part, no correction/payout
# ---------------------------------------------------------------------------


def test_e2_rejected_challenge_forfeits_only_agreed_part_and_pays_nothing(env):
    world = build_monitoring_world(
        env,
        track="RESPONSIBILITY",
        with_news=False,
        name="late-report-e2",
    )
    att = world.attv
    case_id = world.case_id
    p1 = world.p1_claim_id
    _run_all(world, D180)

    filed = _file_direct_late_challenge(
        world,
        materials=[
            {
                "title": "B 的补充核对",
                "text": "核对培训合同与签到记录后确认，相关培训属于普通客户支持，不构成技术支持。",
                "content": {"signals": ["compliant"]},
            }
        ],
        grounds="迟到的举报：请复核原报告；若核对后确为普通客户支持，请维持原结论。",
        request_key="e2-challenge",
    )
    challenge_id = filed["challenge_id"]
    assert filed["status"] == CHALLENGE_OPEN and filed["late_evidence"] is True
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHALLENGE_DEPOSIT

    reviewed = att.review_challenge(challenge_id, actor_id=D, now=D200_1)
    assert reviewed["ruling"] == CHALLENGE_UPHELD and reviewed["final"] is True
    assert reviewed["claim_id"] is None
    ch = att.get_challenge(JIA, challenge_id)
    assert ch["status"] == CHALLENGE_UPHELD and ch["final"] is True
    assert ch["deposit_status"] == "PARTIAL"
    detail = ch["ruling_detail"]
    assert detail["finance_settled"] is True
    assert detail["finance_outcome"] == CHALLENGE_UPHELD
    assert detail["guarantee_consumed"] == 0.0
    assert detail["late_evidence"] is True and detail["track"] == "RESPONSIBILITY"
    assert detail["payout_amount"] == 0.0

    # Original report untouched; no correction claim; no C bond payout.
    claims = att.list_claims(JIA, case_id, as_of=D200_1)
    assert len(claims) == 6 and {c["conclusion"] for c in claims} == {CONCLUSION_NOT_FOUND}
    assert all(c["validity_status"] == CLAIM_ACTIVE for c in claims)
    assert att.get_claim(JIA, p1, as_of=D200_1)["conclusion"] == CONCLUSION_NOT_FOUND
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - UPHOLD_REVIEW_FEE - UPHOLD_FORFEIT
    assert world.cash(D_OPERATING) == UPHOLD_REVIEW_FEE
    assert world.cash(C_OPERATING) == CERT_FEE + UPHOLD_FORFEIT
    assert world.cash(C_BOND) == BOND_CASH
    assert world.cash(JIA) == BASE_CASH[JIA] - RETAINER_FEE - CERT_FEE
    assert world.cash(YI) == BASE_CASH[YI] + RETAINER_FEE - TRAINING_FEE
    pays = payments_by_key(att, case_id)
    assert set(pays) == {
        f"case:{case_id}:fee_escrow",
        f"case:{case_id}:fee_release",
        f"challenge:{challenge_id}:deposit",
        f"challenge:{challenge_id}:review_fee_challenger",
        f"challenge:{challenge_id}:deposit_forfeit",
        f"challenge:{challenge_id}:deposit_refund",
    }
    assert pays[f"challenge:{challenge_id}:review_fee_challenger"]["amount"] == UPHOLD_REVIEW_FEE
    assert pays[f"challenge:{challenge_id}:deposit_forfeit"]["amount"] == UPHOLD_FORFEIT
    assert pays[f"challenge:{challenge_id}:deposit_forfeit"]["to_account"] == C_OPERATING
    assert pays[f"challenge:{challenge_id}:deposit_refund"]["amount"] == (
        CHALLENGE_DEPOSIT - UPHOLD_REVIEW_FEE - UPHOLD_FORFEIT
    )
    res = reservation(case_id)
    assert res["status"] == "RELEASED"
    assert res["consumed_amount"] == 0.0 and res["released_amount"] == GUARANTEE_LIMIT
    assert att.get_case(JIA, case_id)["guarantee_reserved"] == 0.0
    assert "guarantee_payout" not in " ".join(pays) and "client_share" not in " ".join(pays)

    # No 5,000,000 breach payment and no reward; B loses only the agreed
    # 30,000 review fee + 10,000 forfeit.
    after = _run_all(world, D200_1)
    for role in ("breach_fixed", "breach_follow", "reward_follow"):
        _assert_rule(after[role], executed=False, value="NOT_ACCEPTED")
    assert world.cash(JIA) == BASE_CASH[JIA] - RETAINER_FEE - CERT_FEE
    assert world.cash(YI) == BASE_CASH[YI] + RETAINER_FEE - TRAINING_FEE

    history = credit_history(att, YI, YI, as_of=D201)
    assert history["summary"]["attestation"]["statements_by_conclusion"] == {"NOT_FOUND": 6}
    assert history["summary"]["attestation"]["challenges_by_ruling"] == {"UPHELD": 1}
    assert history["summary"]["attestation"]["judgment_overturned_by_review"] == 0
    assert_neutral_credit(history)
    _assert_no_motive_or_fraud_label(history)
    assert credit_records(history, classification="guarantee_payout") == []
    upstream = credit_records(history, classification="challenge_upheld")
    assert upstream and "not a finding" in " ".join(upstream[0].get("caveats") or []).lower()

    # Replay: no double charge, forfeit, review or adapter call.
    before = (ledger_count(), world.cash(B), world.cash(C_OPERATING), world.cash(D_OPERATING))
    replay = att.tick(now=D200_1)
    assert replay["adapter_calls"] == 0 and replay["challenges_reviewed"] == []
    assert (ledger_count(), world.cash(B), world.cash(C_OPERATING), world.cash(D_OPERATING)) == before


# ---------------------------------------------------------------------------
# F1/F3. C exits: missing reports and incomplete records are not findings
# ---------------------------------------------------------------------------


def test_f_exited_agency_records_missing_and_incomplete_without_finding(env):
    world = setup_room(env, name="late-report-f-exit", bond_cash=50_000.0)
    att = world.attv
    assert world.cash(JIA) == 2_000_000.0 and world.cash(B) == 500_000.0

    small = _zero_rule_overrides(deposit=10_000.0)
    periodic_request = monitoring_request(
        mode="PERIODIC",
        obs_start=D0,
        obs_end=D2,
        interval=86400,
        fee=10_000.0,
        guarantee_limit=20_000.0,
        challenge_window_seconds=86400,
        responsibility_period_seconds=86400,
        track=None,
        challenge_policy_overrides=small,
    )
    case_periodic = open_case_for(
        world, request=periodic_request, request_key="f-periodic", now=D0
    )
    submit_neutral_material(world, case_periodic, request_key="f-neutral", now=D0)

    exception_request = monitoring_request(
        mode="EXCEPTION",
        obs_start=D0,
        obs_end=D2,
        interval=None,
        fee=5_000.0,
        guarantee_limit=10_000.0,
        challenge_window_seconds=86400,
        responsibility_period_seconds=0,
        track=None,
        challenge_policy_overrides=small,
    )
    case_exception = open_case_for(
        world, request=exception_request, request_key="f-exception", now=D0
    )
    att.submit_material(
        case_id=case_exception,
        actor_id=JIA,
        title="触发异常审查的材料",
        text="线索称乙可能向竞争者提供技术支持，等待 C 核查。",
        content={"signals": ["violation"], "trigger": True},
        request_key="f-trigger",
        now=D0,
    )
    # A real contracted consequence bound to the p1 window: if no finding is
    # issued, it must not pay 5,000,000.
    create_bound_contract(
        world,
        case_id=case_periodic,
        role="breach_follow",
        follow=True,
        payer=YI,
        payee=JIA,
        amount=BREACH_AMOUNT,
        title="退出后的违约赔偿（绑定 p1 报告）",
        now=D0,
        period_index=1,
        obs_start=D1,
        obs_end=D2,
    )
    # Both cases hold escrowed fees and active guarantee reservations.
    assert world.cash(JIA) == 2_000_000.0 - 15_000.0
    assert reservation(case_periodic)["status"] == "ACTIVE"
    assert reservation(case_exception)["status"] == "ACTIVE"
    assert world.cash(att.get_case(JIA, case_periodic)["escrow_account"]) == 10_000.0
    assert world.cash(att.get_case(JIA, case_exception)["escrow_account"]) == 5_000.0
    assert world.cash(C_BOND) == 50_000.0

    # C completes its exit on day 1; nothing is fabricated or silently moved.
    world.set_time(D1)
    exited = att.complete_exit(
        service_id=C, operator_id=C, note="operator retired; institution records retained", now=D1
    )
    assert exited["service"]["status"] == "TERMINATED"
    # C can no longer issue new work; existing cases fall to the agreed path.
    calls_before = att.adapter_call_count()
    tick_d2 = world.tick(D2)
    assert tick_d2["errors"] == []
    assert tick_d2["adapter_calls"] == 0
    assert att.adapter_call_count() == calls_before == 0
    assert {item["case_id"] for item in tick_d2["missing_reports"]} == {case_periodic}
    assert {item["case_id"] for item in tick_d2["incomplete_records"]} == {case_exception}
    assert world.cash(C_OPERATING) == 0.0  # C earned no fee and no refund was fabricated
    assert world.cash(JIA) == 2_000_000.0 - 15_000.0

    periodic_claims = att.list_claims(JIA, case_periodic, as_of=D2)
    assert len(periodic_claims) == 2
    assert {c["statement_kind"] for c in periodic_claims} == {"MISSING_REPORT"}
    assert {c["conclusion"] for c in periodic_claims} == {CONCLUSION_NO_REPORT}
    assert all(c["investigated"] is False for c in periodic_claims)
    assert all("not a finding" in c["public_summary"].lower() for c in periodic_claims)
    p0_claim = next(c for c in periodic_claims if c["period_index"] == 0)
    incomplete_claim = att.list_claims(JIA, case_exception, as_of=D2)[0]
    assert incomplete_claim["conclusion"] == CONCLUSION_INCOMPLETE
    assert incomplete_claim["investigated"] is False
    assert "not a finding" in incomplete_claim["public_summary"].lower()
    assert att.get_case(JIA, case_periodic)["status"] == "AWAITING_SERVICE"
    assert att.get_case(JIA, case_exception)["status"] == "ISSUED"
    assert att.get_case(JIA, case_periodic)["close_at"] == day(4)
    assert att.get_case(JIA, case_exception)["close_at"] == day(3)

    # B may still file a challenge against a MISSING_REPORT entry, but it can
    # never be reviewed into a finding: recorded NO_REVIEW, no deposit, no
    # adapter call, no ledger movement.
    ledger_before = ledger_count()
    b_cash_before = world.cash(B)
    world.set_time(day(2, hour=10))
    challenge = att.submit_challenge(
        case_id=case_periodic,
        challenger_id=B,
        claim_id=p0_claim["claim_id"],
        grounds="C 退出未交付报告，我要求补做 p0 期复核。",
        materials=[{"title": "B 的说明", "text": "B 已取得付款记录。", "content": {"signals": ["violation"]}}],
        request_key="f-missing-challenge",
        now=day(2, hour=10),
    )
    assert challenge["status"] == CHALLENGE_NO_REVIEW and challenge["final"] is True
    assert challenge["deposit_paid"] is False and challenge["deposit_amount"] == 0.0
    assert "missing-report entry is not a finding" in challenge["challenge"]["ruling_reason"]
    assert world.cash(B) == b_cash_before
    assert ledger_count() == ledger_before
    assert att.adapter_call_count() == 0

    # Bounded freeze: at day 3 the exception case is not yet closed (not
    # strictly past close_at); at day 5 both close, refund escrowed fees and
    # release every guarantee reservation.
    at_d3 = world.tick(D3)
    assert at_d3["cases_closed"] == []
    assert reservation(case_periodic)["status"] == "ACTIVE"
    assert reservation(case_exception)["status"] == "ACTIVE"
    at_d5 = world.tick(D5)
    assert at_d5["adapter_calls"] == 0
    assert {item["case_id"] for item in at_d5["cases_closed"]} == {case_periodic, case_exception}
    assert world.cash(JIA) == 2_000_000.0
    assert world.cash(att.get_case(JIA, case_periodic)["escrow_account"]) == 0.0
    assert world.cash(att.get_case(JIA, case_exception)["escrow_account"]) == 0.0
    assert reservation(case_periodic)["status"] == "RELEASED"
    assert reservation(case_periodic)["consumed_amount"] == 0.0
    assert reservation(case_periodic)["released_amount"] == 20_000.0
    assert reservation(case_exception)["status"] == "RELEASED"
    assert reservation(case_exception)["released_amount"] == 10_000.0
    assert att.get_case(JIA, case_periodic)["status"] == "CLOSED"
    assert att.get_case(JIA, case_exception)["status"] == "CLOSED"
    assert att.get_case(JIA, case_periodic)["guarantee_reserved"] == 0.0
    assert att.get_case(JIA, case_exception)["guarantee_reserved"] == 0.0
    assert world.cash(C_BOND) == 50_000.0 and world.cash(C_OPERATING) == 0.0 and world.cash(D_OPERATING) == 0.0
    assert world.cash(B) == 500_000.0
    assert set(payments_by_key(att, case_periodic)) == {
        f"case:{case_periodic}:fee_escrow",
        f"case:{case_periodic}:fee_refund",
    }
    assert set(payments_by_key(att, case_exception)) == {
        f"case:{case_exception}:fee_escrow",
        f"case:{case_exception}:fee_refund",
    }

    # The fixed "breach" consequence sees no FOUND and does not pay; no fault
    # finding against 乙 or C was created by the exit or interruption.
    event = run_bound_contract(world, "breach_follow", actor_id=YI, now=D5)
    _assert_rule(event, executed=False, value="NOT_ACCEPTED")
    assert world.cash(YI) == BASE_CASH[YI] and world.cash(JIA) == 2_000_000.0
    assert ledger_count() == ledger_before + 4  # two fee refunds (2 legs each) after the challenge

    history = credit_history(att, YI, YI, as_of=D5)
    assert history["summary"]["attestation"]["statements_by_conclusion"] == {
        "NO_REPORT": 2,
        "INCOMPLETE": 1,
    }
    assert history["summary"]["attestation"]["judgment_overturned_by_review"] == 0
    assert_neutral_credit(history)
    assert credit_records(history, classification="guarantee_payout") == []
    assert "FOUND" not in blob(history["summary"])
    public = credit_history(att, PUBLIC, YI, as_of=D5)
    assert public["coverage"]["visible_record_count"] == 0


# ---------------------------------------------------------------------------
# F2. D becomes unavailable mid-review: NO_REVIEW, refund, release
# ---------------------------------------------------------------------------


def test_f_reviewer_unavailable_mid_review_refunds_and_releases(env):
    world = setup_room(env, name="late-report-f-reviewer", bond_cash=20_000.0)
    att = world.attv
    overrides = {
        "max_challenges": 1,
        "deposit": 10_000.0,
        "on_uphold": {
            "review_fee": 0.0,
            "review_fee_payer": "CHALLENGER",
            "forfeit_to_service": 0.0,
        },
        "on_overturn": {
            "review_fee": 1_000.0,
            "review_fee_payer": "SERVICE",
            "payout_amount": 5_000.0,
            "payout_to": "CHALLENGER",
            "client_share": 0.0,
        },
        "on_insufficient": {"review_fee": 0.0, "review_fee_payer": "SPLIT"},
    }
    request = monitoring_request(
        mode="EXCEPTION",
        obs_start=D0,
        obs_end=D2,
        interval=None,
        fee=10_000.0,
        guarantee_limit=20_000.0,
        challenge_window_seconds=86400,
        responsibility_period_seconds=0,
        track=None,
        challenge_policy_overrides=overrides,
    )
    case_id = open_case_for(world, request=request, request_key="f2-case", now=D0)
    att.submit_material(
        case_id=case_id,
        actor_id=JIA,
        title="C 的初步材料",
        text="乙方说明：相关培训仅为普通客户支持。",
        content={"trigger": True},
        request_key="f2-trigger",
        now=D0,
    )
    report = world.tick(D2)
    assert report["errors"] == [] and report["adapter_calls"] == 1
    claim_id = report["exception_reports"][0]["claim_id"]
    claim = att.get_claim(JIA, claim_id, as_of=D2)
    assert claim["conclusion"] == CONCLUSION_NOT_FOUND
    assert claim["challengeable_until"] == D3
    assert world.cash(JIA) == 2_000_000.0 - 10_000.0
    assert world.cash(C_OPERATING) == 10_000.0  # fee released on substantive report
    assert world.cash(C_BOND) == 20_000.0
    assert reservation(case_id)["status"] == "ACTIVE"

    create_bound_contract(
        world,
        case_id=case_id,
        role="breach_follow",
        follow=True,
        payer=YI,
        payee=JIA,
        amount=BREACH_AMOUNT,
        title="复核期内的违约赔偿（绑定原报告）",
        now=D2,
        period_index=None,
        obs_start=D0,
        obs_end=D2,
    )
    before_event = run_bound_contract(world, "breach_follow", actor_id=YI, now=D2)
    _assert_rule(before_event, executed=False, value="NOT_ACCEPTED")

    # B files a timely challenge while D is still active; the deposit is real.
    world.set_time(day(2, hour=10))
    filed = att.submit_challenge(
        case_id=case_id,
        challenger_id=B,
        claim_id=claim_id,
        grounds="B 认为 C 漏看了技术支持证据。",
        materials=[{"title": "B 的线索", "text": "培训与付款记录。", "content": {"signals": ["compliant"]}}],
        request_key="f2-challenge",
        now=day(2, hour=10),
    )
    challenge_id = filed["challenge_id"]
    assert filed["status"] == CHALLENGE_OPEN and filed["deposit_paid"] is True
    escrow = att.get_case(JIA, case_id)["escrow_account"]
    assert world.cash(B) == 490_000.0 and world.cash(escrow) == 10_000.0

    # D goes offline before the review tick; the agreed fallback is NO_REVIEW:
    # refund the deposit, release the guarantee, keep the original statement.
    world.set_time(day(2, hour=11))
    exited = att.complete_exit(
        service_id=D, operator_id=D, note="independent review seat offline", now=day(2, hour=11)
    )
    assert exited["service"]["status"] == "TERMINATED"
    calls_before = att.adapter_call_count(case_id=case_id)
    tick = world.tick(day(2, hour=12))
    assert tick["errors"] == [] and tick["adapter_calls"] == 0
    assert att.adapter_call_count(case_id=case_id) == calls_before == 1
    ch = att.get_challenge(JIA, challenge_id)
    assert ch["status"] == CHALLENGE_NO_REVIEW and ch["final"] is True
    assert ch["deposit_status"] == "REFUNDED"
    assert ch["ruling_detail"]["finance_settled"] is True
    assert ch["ruling_detail"]["finance_outcome"] == CHALLENGE_NO_REVIEW
    assert "unavailable" in ch["ruling_reason"].lower()
    assert world.cash(B) == 500_000.0 and world.cash(escrow) == 0.0
    assert world.cash(C_BOND) == 20_000.0 and world.cash(C_OPERATING) == 10_000.0
    assert world.cash(D_OPERATING) == 0.0
    res = reservation(case_id)
    assert res["status"] == "RELEASED" and res["consumed_amount"] == 0.0 and res["released_amount"] == 20_000.0
    assert att.get_case(JIA, case_id)["guarantee_reserved"] == 0.0
    assert att.get_case(JIA, case_id)["status"] == "ISSUED"
    assert att.get_claim(JIA, claim_id, as_of=D2)["conclusion"] == CONCLUSION_NOT_FOUND
    assert att.get_claim(JIA, claim_id, as_of=day(2, hour=12))["validity_status"] == CLAIM_ACTIVE
    assert att.list_claims(JIA, case_id, as_of=day(2, hour=12)) == [
        att.get_claim(JIA, claim_id, as_of=day(2, hour=12))
    ]
    pays = payments_by_key(att, case_id)
    assert set(pays) == {
        f"case:{case_id}:fee_escrow",
        f"case:{case_id}:fee_release",
        f"challenge:{challenge_id}:deposit",
        f"challenge:{challenge_id}:deposit_refund",
    }
    assert "guarantee_payout" not in " ".join(pays) and "review_fee" not in " ".join(pays)

    # Bounded freeze: the case closes after its agreed close_at (day 3) with
    # no further payment or adapter call; no finding against 乙 or C.
    after = world.tick(day(4))
    assert after["adapter_calls"] == 0
    assert any(item["case_id"] == case_id for item in after["cases_closed"])
    assert att.get_case(JIA, case_id)["status"] == "CLOSED"
    event = run_bound_contract(world, "breach_follow", actor_id=YI, now=day(4))
    _assert_rule(event, executed=False, value="NOT_ACCEPTED")
    assert world.cash(JIA) == 2_000_000.0 - 10_000.0
    assert world.cash(YI) == BASE_CASH[YI]
    assert world.cash(C_BOND) == 20_000.0 and world.cash(C_OPERATING) == 10_000.0
    assert world.cash(B) == 500_000.0

    history = credit_history(att, YI, YI, as_of=day(4))
    assert history["summary"]["attestation"]["statements_by_conclusion"] == {"NOT_FOUND": 1}
    assert history["summary"]["attestation"]["judgment_overturned_by_review"] == 0
    assert_neutral_credit(history)
    assert credit_records(history, classification="guarantee_payout") == []
    _assert_no_motive_or_fraud_label(history)
