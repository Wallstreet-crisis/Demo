"""P6 experiment 1: the late report (design 18 E01 §7, §5-§10).

The scenario is driven entirely through real services and an isolated SQLite
room (see ``late_report_fixture.py``): real period reports, real challenges,
real independent review, real ledger payments/refunds/guarantee payouts, real
attestation-bound contracts, real news/chat receipts and the public
``NewsEvidenceService`` pack.  No test edits the ledger, claims or payments
directly and no online model is used.

Scenarios (same story, different accepted terms / evidence):

* A  C is final with no review liability (SELF_FINAL + no late-evidence track);
* B  ordinary challenge window ended, but C still has an independent
     responsibility period (``responsibility_period_seconds`` + per-case
     ``late_evidence`` track ``RESPONSIBILITY``); 乙's contract is fixed to the
     original report, so only C's reserved bond pays;
* C  contract allows late-evidence pursuit (``track=LATE_EVIDENCE``); the same
     p1 report is referenced by a fixed contract and a follow-corrections
     contract; after the correction the following contract pays 5,000,000 and
     B's reward contract pays 200,000, while the fixed contract does not pay;
* D  C proactively corrects FOUND -> NOT_FOUND; old version/payment retained,
     old view and old payment do not roll back; new compensation is a separate
     real contract payment;
* E  B's evidence is insufficient (INSUFFICIENT_MATERIAL) or rejected (UPHELD);
     no automatic punishment of B beyond the agreed deposit split, no false
     payout, no 5,000,000 breach payment;
* F  C exits / D is unavailable: procedurally agreed fallbacks (MISSING_REPORT
     / INCOMPLETE / NO_REVIEW), no finding against 乙 or C, bounded freeze with
     fee refund / guarantee release;
* G  乙 did not violate; B misread a real economic behaviour (NOT_FOUND /
     DEFAULT_PASS).  B may still lawfully challenge and fail; no fabricated
     world fact, no fraud/motive finding, no automatic sanction of B.

Experimental per-case configuration: ``challenge_policy.late_evidence =
{"allow": true, "track": "LATE_EVIDENCE" | "RESPONSIBILITY"}`` is only used in
B, C, E, G.  It is opt-in per accepted terms (default absent/false keeps the
old terminal ``LATE`` semantics), needs ``responsibility_period_seconds > 0``
and is limited to PERIODIC/EXCEPTION cases.  It is an experiment proposal, not
a global rule (see design 18 E01 §7 "留待决定").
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
    D70,
    D85,
    D86,
    D90,
    D95,
    D99,
    D100,
    D110,
    D120,
    D150,
    D180,
    D190,
    D199,
    D200,
    D200_1,
    D200_2,
    D201,
    D201_1,
    D210,
    D211,
    D360,
    D361,
    D400,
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
    cash_transfer,
    challenge_policy,
    challenge_spec,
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

from ifrontier.infra.sqlite.db import close_connection, get_connection  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.services import attestation_adapters as adapters_module  # noqa: E402
from ifrontier.services.attestation_registry import (  # noqa: E402
    AttestationConflictError,
    AttestationNotFoundError,
    AttestationStateError,
    AttestationValidationError,
    CHALLENGE_LATE,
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
from ifrontier.services.attestation_services import AttestationService  # noqa: E402


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _run_all_contracts(world, now):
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


def _assert_no_motive_or_fraud_blob(value):
    # Classification labels must never appear.  Neutral caveats such as
    # "deception/fraud and other motives are not inferred" are expected and
    # explicitly say the opposite, so only label tokens are rejected.
    text = blob(value)
    for forbidden in ("FRAUDSTER", "DISHONEST", "INTENTIONAL_DECEPTION", "欺诈", "恶意", "动机"):
        assert forbidden not in text, forbidden


def _snapshot_economics(world, case_id):
    return {
        "cash": {
            account: world.cash(account)
            for account in (JIA, YI, B, C_BOND, C_OPERATING, D_OPERATING)
        },
        "ledger": ledger_count(),
        "adapter_calls": world.attv.adapter_call_count(),
        "case": world.attv.get_case(JIA, case_id, as_of=D400),
        "claims": [
            (c["claim_id"], c["validity_status"], c["conclusion"])
            for c in world.attv.list_claims(JIA, case_id)
        ],
        "payments": sorted(payments_by_key(world.attv, case_id)),
        "reservation": reservation(case_id),
    }


def _assert_replay_is_idempotent(world, case_id, *, now):
    before = _snapshot_economics(world, case_id)
    report = world.tick(now)
    assert report["adapter_calls"] == 0
    assert report["challenges_reviewed"] == [] and report["challenges_finalized"] == []
    after = _snapshot_economics(world, case_id)
    assert after == before
    return report


# ---------------------------------------------------------------------------
# C. Late-evidence pursuit: follow corrections pays 5M, fixed version does not
# ---------------------------------------------------------------------------


def test_c_late_evidence_pursuit_pays_following_contract_not_fixed(env):
    world = build_monitoring_world(env, track="LATE_EVIDENCE")
    att = world.attv
    case_id = world.case_id
    p1 = world.p1_claim_id
    assert p1 == world.claim_ids[TARGET_PERIOD]

    # --- initial state: real payments and the p1 report ---------------------
    case = att.get_case(JIA, case_id, as_of=D180)
    assert case["mode"] == "PERIODIC"
    assert case["responsibility_period_seconds"] == RESPONSIBILITY
    assert case["close_at"] == D360 and case["challenge_window_seconds"] == CHALLENGE_WINDOW
    assert case["policy"]["challenge"]["late_evidence"] == {
        "allow": True,
        "track": "LATE_EVIDENCE",
    }
    assert case["status"] == "ISSUED" and case["guarantee_reserved"] == GUARANTEE_LIMIT
    assert case["escrow_account"] == "attestation:case:%s:escrow" % case_id
    assert reservation(case_id)["status"] == "ACTIVE"
    assert world.cash(JIA) == BASE_CASH[JIA] - RETAINER_FEE - CERT_FEE
    assert world.cash(YI) == BASE_CASH[YI] + RETAINER_FEE - TRAINING_FEE + CHAT_INTRO_FEE
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE
    assert world.cash(C_BOND) == BOND_CASH and world.cash(C_OPERATING) == CERT_FEE
    assert world.cash(D_OPERATING) == 0.0
    # The real retainer and the real training payment stay on the ledger.
    assert settlement_ledger(world.retainer_event) == [("user:jia", -1_000_000.0), ("user:yi", 1_000_000.0)]
    assert settlement_ledger(world.receipt_event) == [("user:b", 50_000.0), ("user:yi", -50_000.0)]
    assert len([r for r in ledger_rows(B) if r["delta"] == -CHAT_INTRO_FEE]) == 1

    claim = att.get_claim(JIA, p1, as_of=D60)
    assert claim["statement_kind"] == "PERIOD_REPORT" and claim["conclusion"] == CONCLUSION_NOT_FOUND
    assert claim["challengeable_until"] == D90  # ordinary 30-day window ends on day 90
    assert att.adapter_call_count(case_id=case_id) == 6  # one offline report per period
    assert len(att.list_claims(JIA, case_id, as_of=D190)) == 6

    # --- before the late evidence: both bound contracts are NOT_ACCEPTED ----
    before_events = _run_all_contracts(world, D180)
    for role in ("breach_fixed", "breach_follow", "reward_follow"):
        _assert_rule(before_events[role], executed=False, value="NOT_ACCEPTED")
    assert world.cash(JIA) == BASE_CASH[JIA] - RETAINER_FEE - CERT_FEE
    assert world.cash(YI) == BASE_CASH[YI] + RETAINER_FEE - TRAINING_FEE + CHAT_INTRO_FEE
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE

    # --- B's evidence pack: real receipt, private intel, chat, assertions ----
    signals = {
        world.news_ids["item_v1"]: ["violation"],
        world.news_ids["item_v3"]: ["violation"],
        world.news_ids["item_receipt"]: ["violation"],
    }
    submitted = submit_pack(world, case_id=case_id, signals=signals, now=D200)
    item_map = submitted["item_material_map"]
    assert submitted["idempotent"] is False
    assert submitted["audience_counts"] == {
        "CASE": 9,
        "REVIEWER_ONLY": 1,
        "SERVICE_ONLY": 0,
        "PRIVATE": 0,
    }
    assert submitted["withheld_item_ids"] == [world.news_ids["item_draft"]]
    assert set(submitted["manifests"]) == {"CASE", "REVIEWER"}
    pack_id = world.pack["pack"]["pack_id"]
    case_item_ids = [
        world.news_ids[key]
        for key in (
            "item_v1",
            "item_v2",
            "item_v3",
            "item_receipt",
            "item_public",
            "item_claim",
            "item_subject_msg",
            "item_decl",
            "item_owned",
        )
    ]
    reviewer_only_material = item_map[world.news_ids["item_informant"]]
    case_manifest = submitted["manifests"]["CASE"]["material_id"]
    reviewer_manifest = submitted["manifests"]["REVIEWER"]["material_id"]
    assert world.news_ids["item_draft"] not in item_map
    assert world.news_ids["item_informant"] in item_map

    # Read scopes: B/甲/乙/C/D see the case; only D and B see reviewer-only;
    # C's view never contains the reviewer-only item or B's draft.
    c_mats = att.list_materials(C, case_id, include_content=True)
    d_mats = att.list_materials(D, case_id, include_content=True)
    b_mats = att.list_materials(B, case_id, include_content=True)
    jia_mats = att.list_materials(JIA, case_id, include_content=True)
    yi_mats = att.list_materials(YI, case_id, include_content=True)
    c_ids = {m["material_id"] for m in c_mats}
    d_ids = {m["material_id"] for m in d_mats}
    b_ids = {m["material_id"] for m in b_mats}
    jia_ids = {m["material_id"] for m in jia_mats}
    yi_ids = {m["material_id"] for m in yi_mats}
    case_material_ids = {item_map[item_id] for item_id in case_item_ids}
    assert case_material_ids | {case_manifest} <= c_ids
    assert reviewer_only_material not in c_ids and reviewer_manifest not in c_ids
    assert set(item_map.values()) | {case_manifest, reviewer_manifest} <= d_ids
    assert set(item_map.values()) | {case_manifest, reviewer_manifest} <= b_ids
    assert case_material_ids | {case_manifest} <= jia_ids and case_material_ids | {case_manifest} <= yi_ids
    assert reviewer_only_material not in jia_ids and reviewer_only_material not in yi_ids
    assert reviewer_manifest not in jia_ids and reviewer_manifest not in yi_ids
    c_blob = texts(c_mats)
    d_blob = texts(d_mats)
    assert "内部工作假设" not in c_blob and "我是培训项目内部人员" not in c_blob
    assert reviewer_only_material not in c_blob
    assert "我是培训项目内部人员" in d_blob  # D may read the protected source
    assert "内部工作假设" not in d_blob and world.news_ids["item_draft"] not in d_blob
    # C/D cannot read B's draft; generic denial is indistinguishable from missing.
    with pytest.raises(AttestationNotFoundError):
        att.get_material(C, reviewer_only_material)
    with pytest.raises(AttestationNotFoundError):
        att.get_material(C, str(uuid4()))
    with pytest.raises(AttestationNotFoundError):
        att.get_material(JIA, reviewer_only_material)
    assert att.get_material(D, reviewer_only_material)["content"]["version_id"] == world.news_ids["informant_msg_id"]
    assert att.get_material(B, reviewer_only_material)["content"]["version_id"] == world.news_ids["informant_msg_id"]
    # Outsider / public cannot enumerate the case, materials, statements or pack.
    for observer in (OUTSIDER, PUBLIC):
        for call in (
            lambda o=observer: att.get_case(o, case_id),
            lambda o=observer: att.list_materials(o, case_id),
            lambda o=observer: att.get_claim(o, p1),
            lambda o=observer: att.list_challenges(o, case_id),
        ):
            with pytest.raises(AttestationNotFoundError):
                call()
    assert world.evv.get_pack(pack_id, OUTSIDER)["status"] == "UNAUTHORIZED"
    assert world.evv.trace_pack(pack_id, OUTSIDER)["status"] == "UNAUTHORIZED"
    trace = world.evv.trace_pack(pack_id, B)
    assert trace["ok"] is True and trace["facts_established"] == []
    assert trace["truth_status"] == "NOT_ADJUDICATED"
    assert world.news_ids["item_draft"] in trace["assertion_only_item_ids"]
    assert world.news_ids["item_claim"] in trace["assertion_only_item_ids"]
    assert world.news_ids["item_subject_msg"] in trace["assertion_only_item_ids"]
    # Submission wrote no fact and moved no news ownership/delivery.
    facts_before = (table_count("company_facts"), table_count("world_fact_records"))
    ownership_before = table_count("news_ownership")
    deliveries_before = table_count("news_deliveries")

    # --- same request key / same evidence: idempotent, no second deposit -----
    again = submit_pack(world, case_id=case_id, signals=signals, now=D200)
    assert again["idempotent"] is True and again["material_ids"] == submitted["material_ids"]
    conflict = world.evv.submit_pack_to_case(
        pack_id,
        case_id=case_id,
        actor_id=B,
        adapter_signals={world.news_ids["item_v1"]: ["violation"]},
        request_key="late-report-submit",
        now=D200,
    )
    assert conflict["status"] == "CONFLICT"

    # --- file the late challenge at day 200 ---------------------------------
    grounds = "迟到的举报：培训、真实付款与乙的虚假陈述。"
    spec = challenge_spec(world, grounds=grounds, now=D200)
    assert {i["item_id"] for i in spec["content"]["items"]} == set(case_item_ids)
    assert "内部工作假设" not in texts(spec) and "我是培训项目内部人员" not in texts(spec)
    calls_before_filing = att.adapter_call_count(case_id=case_id)
    ledger_before_filing = ledger_count()
    world.set_time(D200)
    filed = att.submit_challenge(
        case_id=case_id,
        challenger_id=B,
        claim_id=p1,
        grounds=grounds,
        materials=[spec],
        request_key="late-report-challenge",
        now=D200,
    )
    challenge_id = filed["challenge_id"]
    assert filed["status"] == CHALLENGE_OPEN
    assert filed["late_evidence"] is True and filed["track"] == "LATE_EVIDENCE"
    assert filed["deposit_paid"] is True and filed["deposit_amount"] == CHALLENGE_DEPOSIT
    detail = filed["challenge"]["ruling_detail"]
    assert detail["late_evidence"] is True and detail["track"] == "LATE_EVIDENCE"
    assert detail["filed_after_challengeable_until"] is True and detail["finance_settled"] is False
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE - CHALLENGE_DEPOSIT
    escrow = att.get_case(JIA, case_id, as_of=D200)["escrow_account"]
    assert world.cash(escrow) == CHALLENGE_DEPOSIT
    assert att.adapter_call_count(case_id=case_id) == calls_before_filing == 6
    assert ledger_count() == ledger_before_filing + 2  # one double-entry deposit

    # Identical replay is idempotent; same key + different content conflicts;
    # the same evidence under a new key is blocked before any deposit.
    replay = att.submit_challenge(
        case_id=case_id,
        challenger_id=B,
        claim_id=p1,
        grounds=grounds,
        materials=[spec],
        request_key="late-report-challenge",
        now=D200_1,
    )
    assert replay["idempotent"] is True and replay["challenge_id"] == challenge_id
    assert replay["deposit_paid"] is True
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE - CHALLENGE_DEPOSIT
    with pytest.raises(AttestationConflictError):
        att.submit_challenge(
            case_id=case_id,
            challenger_id=B,
            claim_id=p1,
            grounds=grounds + "（改写）",
            materials=[spec],
            request_key="late-report-challenge",
            now=D200_1,
        )
    with pytest.raises(ChallengeUnavailableError):
        att.submit_challenge(
            case_id=case_id,
            challenger_id=B,
            claim_id=p1,
            grounds=grounds,
            materials=[spec],
            request_key="late-report-challenge-second",
            now=D200_1,
        )
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE - CHALLENGE_DEPOSIT
    assert len(att.list_challenges(JIA, case_id)) == 1
    with pytest.raises(AttestationNotFoundError):
        att.get_challenge(OUTSIDER, challenge_id)
    assert att.get_challenge(B, challenge_id)["challenger_id"] == B

    # --- independent review at day 200 (10:00) ------------------------------
    reviewed = att.review_challenge(challenge_id, actor_id=D, now=D200_1)
    assert reviewed["ruling"] == CHALLENGE_OVERTURNED and reviewed["final"] is True
    new_claim_id = reviewed["claim_id"]
    assert new_claim_id and new_claim_id != p1
    assert att.adapter_call_count(case_id=case_id) == 7
    assert [c["decision_type"] for c in att.list_adapter_calls(case_id=case_id)].count("REVIEW") == 1

    # Append-only correction: old p1 retained; old view sees the old version.
    old_after = att.get_claim(JIA, p1, as_of=D200_1)
    assert old_after["conclusion"] == CONCLUSION_NOT_FOUND
    assert old_after["validity_status"] == CLAIM_SUPERSEDED
    assert old_after["superseded_by_claim_id"] == new_claim_id
    new_claim = att.get_claim(JIA, new_claim_id, as_of=D200_1)
    assert new_claim["statement_kind"] == "CORRECTION" and new_claim["version"] == 2
    assert new_claim["conclusion"] == CONCLUSION_FOUND
    assert new_claim["issuer_id"] == D and new_claim["signer_id"] == f"{D}:reviewer"
    assert new_claim["supersedes_claim_id"] == p1 and new_claim["corrects_claim_id"] == p1
    assert new_claim["period_index"] == TARGET_PERIOD
    assert new_claim["observation_start"] == D30 and new_claim["observation_end"] == D60
    assert new_claim["basis"]["late_evidence"] is True
    assert new_claim["basis"]["track"] == "LATE_EVIDENCE"
    assert new_claim["basis"]["filed_after_challengeable_until"] is True
    assert old_after["root_claim_id"] == new_claim["root_claim_id"] == p1
    assert att.get_claim(JIA, p1, as_of=D190)["validity_status"] == CLAIM_ACTIVE
    with pytest.raises(AttestationNotFoundError):
        att.get_claim(JIA, new_claim_id, as_of=D190)
    with pytest.raises(AttestationNotFoundError):
        att.get_claim(JIA, new_claim_id, as_of=D200)
    assert len(att.list_claims(JIA, case_id, as_of=D190)) == 6
    assert len(att.list_claims(JIA, case_id, as_of=D200_1)) == 7
    case_after = att.get_case(JIA, case_id, as_of=D200_1)
    assert case_after["current_claims"][p1] == new_claim_id
    assert case_after["guarantee_reserved"] == 0.0

    # --- real settlement: deposit refunded + bond payout/client share/fee ---
    assert world.cash(JIA) == BASE_CASH[JIA] - RETAINER_FEE - CERT_FEE + OVERTURN_CLIENT_SHARE
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE + OVERTURN_PAYOUT
    assert world.cash(YI) == BASE_CASH[YI] + RETAINER_FEE - TRAINING_FEE + CHAT_INTRO_FEE
    assert world.cash(C_BOND) == BOND_CASH - GUARANTEE_LIMIT
    assert world.cash(C_OPERATING) == CERT_FEE
    assert world.cash(D_OPERATING) == OVERTURN_SERVICE_FEE
    assert world.cash(escrow) == 0.0
    pays = payments_by_key(att, case_id)
    expected = {
        f"case:{case_id}:fee_escrow",
        f"case:{case_id}:fee_release",
        f"challenge:{challenge_id}:deposit",
        f"challenge:{challenge_id}:deposit_refund",
        f"challenge:{challenge_id}:review_fee_service",
        f"challenge:{challenge_id}:guarantee_payout",
        f"challenge:{challenge_id}:client_share",
    }
    assert set(pays) == expected
    assert pays[f"challenge:{challenge_id}:deposit"]["from_account"] == B
    assert pays[f"challenge:{challenge_id}:deposit"]["to_account"] == escrow
    assert pays[f"challenge:{challenge_id}:deposit"]["amount"] == CHALLENGE_DEPOSIT
    assert pays[f"challenge:{challenge_id}:deposit_refund"]["to_account"] == B
    assert pays[f"challenge:{challenge_id}:deposit_refund"]["amount"] == CHALLENGE_DEPOSIT
    assert pays[f"challenge:{challenge_id}:guarantee_payout"]["to_account"] == B
    assert pays[f"challenge:{challenge_id}:guarantee_payout"]["amount"] == OVERTURN_PAYOUT
    assert pays[f"challenge:{challenge_id}:guarantee_payout"]["from_account"] == C_BOND
    assert pays[f"challenge:{challenge_id}:client_share"]["to_account"] == JIA
    assert pays[f"challenge:{challenge_id}:client_share"]["amount"] == OVERTURN_CLIENT_SHARE
    assert pays[f"challenge:{challenge_id}:review_fee_service"]["to_account"] == D_OPERATING
    assert pays[f"challenge:{challenge_id}:review_fee_service"]["amount"] == OVERTURN_SERVICE_FEE
    assert pays[f"case:{case_id}:fee_escrow"]["amount"] == CERT_FEE
    assert pays[f"case:{case_id}:fee_release"]["to_account"] == C_OPERATING
    res = reservation(case_id)
    assert res["status"] == "CONSUMED"
    assert res["consumed_amount"] == GUARANTEE_LIMIT and res["released_amount"] == 0.0
    ruling = att.get_challenge(JIA, challenge_id)
    assert ruling["status"] == CHALLENGE_OVERTURNED and ruling["final"] is True
    assert ruling["deposit_status"] == "REFUNDED"
    assert ruling["ruling_detail"]["finance_settled"] is True
    assert ruling["ruling_detail"]["finance_outcome"] == CHALLENGE_OVERTURNED
    assert ruling["ruling_detail"]["late_evidence"] is True
    assert ruling["ruling_detail"]["track"] == "LATE_EVIDENCE"
    assert ruling["ruling_detail"]["guarantee_consumed"] == GUARANTEE_LIMIT

    # --- replay/restart-safe: no second review, payment or statement --------
    ledger_after = ledger_count()
    replay_tick = world.tick(D200_1)
    assert replay_tick["adapter_calls"] == 0 and replay_tick["challenges_reviewed"] == []
    replay_review = att.review_challenge(challenge_id, actor_id=D, now=D200_1)
    assert replay_review["idempotent"] is True and replay_review["ruling"] == CHALLENGE_OVERTURNED
    assert ledger_count() == ledger_after
    assert len(payments_by_key(att, case_id)) == 7
    assert len(att.list_claims(JIA, case_id)) == 7
    # A repeated filing against the now-superseded p1 statement is recorded
    # NO_REVIEW (no deposit, no review, no adapter, no reward).  A fresh
    # challenge against the active correction is blocked by the agreed
    # ``max_challenges=1`` before any new deposit.
    world.set_time(D201)
    repeated = att.submit_challenge(
        case_id=case_id,
        challenger_id=B,
        claim_id=p1,
        grounds="再次提交同一批证据，试图重复收费或奖励。",
        materials=[spec],
        request_key="late-report-challenge-third",
        now=D201,
    )
    assert repeated["status"] == CHALLENGE_NO_REVIEW and repeated["final"] is True
    assert repeated["deposit_paid"] is False and repeated["deposit_amount"] == 0.0
    assert "no longer active" in repeated["challenge"]["ruling_reason"]
    with pytest.raises(ChallengeUnavailableError):
        att.submit_challenge(
            case_id=case_id,
            challenger_id=B,
            claim_id=new_claim_id,
            grounds="对更正后的声明再次提出挑战。",
            materials=[spec],
            request_key="late-report-challenge-fourth",
            now=D201,
        )
    assert world.cash(B) == 669_000.0
    assert att.adapter_call_count(case_id=case_id) == 7
    assert len(payments_by_key(att, case_id)) == 7
    assert len(att.list_claims(JIA, case_id)) == 7

    # --- same case, different contract references ---------------------------
    events = _run_all_contracts(world, D200_1)
    _assert_rule(events["breach_fixed"], executed=False, value="NOT_ACCEPTED")
    _assert_rule(events["breach_follow"], executed=True, value="ACCEPTED")
    _assert_rule(events["reward_follow"], executed=True, value="ACCEPTED")
    for event in events.values():
        ev_text = json.dumps(event["condition_evidence"], ensure_ascii=False)
        for forbidden in (case_id, p1, new_claim_id, "training", "SECRET"):
            assert forbidden not in ev_text
    assert ledger_for_event(events["breach_follow"]["settlement_event_id"]) == [
        ("user:jia", BREACH_AMOUNT),
        ("user:yi", -BREACH_AMOUNT),
    ]
    assert ledger_for_event(events["reward_follow"]["settlement_event_id"]) == [
        ("user:b", REWARD_AMOUNT),
        ("user:jia", -REWARD_AMOUNT),
    ]
    assert world.contractsv.get_contract(contract_id=world.contracts_by_role["breach_fixed"])["status"] == "ACTIVE"
    assert world.contractsv.get_contract(contract_id=world.contracts_by_role["breach_follow"])["status"] == "SETTLED"
    assert world.contractsv.get_contract(contract_id=world.contracts_by_role["reward_follow"])["status"] == "SETTLED"
    assert world.cash(JIA) == 5_810_000.0
    assert world.cash(YI) == 1_951_000.0
    assert world.cash(B) == 869_000.0
    assert world.cash(C_BOND) == 1_800_000.0 and world.cash(D_OPERATING) == 20_000.0
    # Old payments are not rolled back by the correction or the new payments.
    assert settlement_ledger(world.retainer_event) == [("user:jia", -1_000_000.0), ("user:yi", 1_000_000.0)]
    assert settlement_ledger(world.receipt_event) == [("user:b", 50_000.0), ("user:yi", -50_000.0)]
    # Running the fixed contract again still pays nothing; the executed rules
    # are once-only and do not pay twice.
    assert rule_events(world.contracts_by_role["breach_follow"])[-1]["executed"] is True
    second_fixed = run_bound_contract(world, "breach_fixed", actor_id=YI, now=D201)
    _assert_rule(second_fixed, executed=False, value="NOT_ACCEPTED")
    assert world.cash(YI) == 1_951_000.0 and world.cash(JIA) == 5_810_000.0
    assert world.cash(B) == 869_000.0

    # --- credit history: versions, as_of and neutrality ---------------------
    history_before = credit_history(att, YI, YI, as_of=D190)
    assert history_before["summary"]["attestation"]["statements_by_conclusion"] == {"NOT_FOUND": 6}
    assert credit_records(history_before, record_type="challenge_ruling") == []
    history = credit_history(att, YI, YI, as_of=D201)
    assert history["summary"]["attestation"]["statements_by_conclusion"] == {
        "NOT_FOUND": 6,
        "FOUND": 1,
    }
    assert history["summary"]["attestation"]["challenges_by_ruling"] == {
        "OVERTURNED": 1,
        "NO_REVIEW": 1,
    }
    assert history["summary"]["attestation"]["judgment_overturned_by_review"] == 1
    assert history["summary"]["attestation"]["voluntary_corrections"] == 0
    assert_neutral_credit(history)
    _assert_no_motive_or_fraud_blob(history)
    public_history = credit_history(att, PUBLIC, YI, as_of=D201)
    assert public_history["coverage"]["visible_record_count"] == 0

    # --- bounded freeze: the case closes after the agreed responsibility end -
    assert _snapshot_economics(world, case_id)["adapter_calls"] == 7
    assert world.tick(D201)["adapter_calls"] == 0
    closing = world.tick(D361)
    assert closing["adapter_calls"] == 0
    assert any(item["case_id"] == case_id for item in closing["cases_closed"])
    closed = att.get_case(JIA, case_id)
    assert closed["status"] == "CLOSED" and closed["closed_at"] == D361
    assert closed["guarantee_reserved"] == 0.0
    assert world.cash(JIA) == 5_810_000.0 and world.cash(YI) == 1_951_000.0 and world.cash(B) == 869_000.0
    with pytest.raises(AttestationStateError):
        att.submit_challenge(
            case_id=case_id,
            challenger_id=B,
            claim_id=p1,
            grounds="after close",
            materials=[spec],
            request_key="after-close",
            now=D361,
        )


# ---------------------------------------------------------------------------
# B. Ordinary window ended; independent responsibility period; fixed contract
# ---------------------------------------------------------------------------


def test_b_responsibility_period_review_and_deferred_settlement(env):
    appeal_policy = {
        "mode": "INDEPENDENT",
        "reviewer_service_id": D,
        "allow_appeal": True,
        "max_review_levels": 2,
        "appeal_window_seconds": 86400,
    }
    world = build_monitoring_world(
        env,
        track="RESPONSIBILITY",
        review_policy=appeal_policy,
        with_follow=False,
        with_reward=True,
        name="late-report-b",
    )
    att = world.attv
    case_id = world.case_id
    p1 = world.p1_claim_id
    assert set(world.contracts_by_role) == {"breach_fixed", "reward_follow"}
    assert att.get_case(JIA, case_id)["close_at"] == D360
    assert att.get_case(JIA, case_id)["responsibility_period_seconds"] == RESPONSIBILITY
    assert att.get_claim(JIA, p1, as_of=D60)["challengeable_until"] == D90

    # Fixed contract and the reward contract both fail before the correction.
    before = _run_all_contracts(world, D180)
    _assert_rule(before["breach_fixed"], executed=False, value="NOT_ACCEPTED")
    _assert_rule(before["reward_follow"], executed=False, value="NOT_ACCEPTED")

    # B submits the same evidence pack; only 乙's fixed contract and B's reward
    # contract exist (no follow-corrections breach contract).
    signals = {
        world.news_ids["item_v1"]: ["violation"],
        world.news_ids["item_v3"]: ["violation"],
        world.news_ids["item_receipt"]: ["violation"],
    }
    submit_pack(world, case_id=case_id, signals=signals, now=D200)
    grounds = "迟到的举报：申请审查 C 在 p1 期的责任。"
    spec = challenge_spec(world, grounds=grounds, now=D200)
    filed = att.submit_challenge(
        case_id=case_id,
        challenger_id=B,
        claim_id=p1,
        grounds=grounds,
        materials=[spec],
        request_key="late-report-b-challenge",
        now=D200,
    )
    challenge_id = filed["challenge_id"]
    assert filed["status"] == CHALLENGE_OPEN
    assert filed["late_evidence"] is True and filed["track"] == "RESPONSIBILITY"
    assert filed["deposit_paid"] is True
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE - CHALLENGE_DEPOSIT

    # First-level review: correction appended, but money waits for the appeal
    # window (appeal_window_seconds=1 day -> deadline D201 10:00).
    first = att.review_challenge(challenge_id, actor_id=D, now=D200_1)
    assert first["ruling"] == CHALLENGE_OVERTURNED and first["final"] is False
    first_claim = first["claim_id"]
    ch = att.get_challenge(JIA, challenge_id)
    assert ch["status"] == CHALLENGE_OVERTURNED and ch["final"] is False
    assert ch["appeal_deadline"] == D201_1
    assert ch["ruling_detail"]["finance_settled"] is False
    assert ch["ruling_detail"]["late_evidence"] is True
    assert ch["ruling_detail"]["track"] == "RESPONSIBILITY"
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE - CHALLENGE_DEPOSIT
    assert world.cash(C_BOND) == BOND_CASH and world.cash(D_OPERATING) == 0.0
    escrow = att.get_case(JIA, case_id)["escrow_account"]
    assert world.cash(escrow) == CHALLENGE_DEPOSIT
    assert att.get_claim(JIA, p1, as_of=D200_2)["validity_status"] == CLAIM_SUPERSEDED
    assert att.get_claim(JIA, first_claim, as_of=D200_2)["conclusion"] == CONCLUSION_FOUND
    assert att.get_claim(JIA, first_claim, as_of=D200_2)["basis"]["track"] == "RESPONSIBILITY"

    # Before the appeal deadline nothing settles and no adapter is called.
    before_deadline = world.tick(D200_2)
    assert before_deadline["adapter_calls"] == 0 and before_deadline["challenges_finalized"] == []
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE - CHALLENGE_DEPOSIT
    assert world.cash(C_BOND) == BOND_CASH
    assert att.get_challenge(JIA, challenge_id)["final"] is False

    # At the deadline the unappealed ruling becomes final and settles once.
    at_deadline = world.tick(D201_1)
    assert at_deadline["errors"] == [] and at_deadline["adapter_calls"] == 0
    finalized = [c for c in at_deadline["challenges_finalized"] if c["challenge_id"] == challenge_id]
    assert len(finalized) == 1 and finalized[0]["ruling"] == CHALLENGE_OVERTURNED
    ch = att.get_challenge(JIA, challenge_id)
    assert ch["final"] is True and ch["ruling_detail"]["finance_settled"] is True
    assert ch["ruling_detail"]["finance_outcome"] == CHALLENGE_OVERTURNED
    assert ch["deposit_status"] == "REFUNDED"
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE + OVERTURN_PAYOUT
    assert world.cash(JIA) == BASE_CASH[JIA] - RETAINER_FEE - CERT_FEE + OVERTURN_CLIENT_SHARE
    assert world.cash(C_BOND) == BOND_CASH - GUARANTEE_LIMIT
    assert world.cash(D_OPERATING) == OVERTURN_SERVICE_FEE
    assert world.cash(escrow) == 0.0
    pays = payments_by_key(att, case_id)
    assert {
        f"challenge:{challenge_id}:deposit",
        f"challenge:{challenge_id}:deposit_refund",
        f"challenge:{challenge_id}:review_fee_service",
        f"challenge:{challenge_id}:guarantee_payout",
        f"challenge:{challenge_id}:client_share",
    } <= set(pays)
    res = reservation(case_id)
    assert res["status"] == "CONSUMED" and res["consumed_amount"] == GUARANTEE_LIMIT
    assert att.adapter_call_count(case_id=case_id) == 7

    # Replay after finalisation: no re-settlement, no second adapter call.
    ledger_after = ledger_count()
    replay = world.tick(D201_1)
    assert replay["adapter_calls"] == 0 and replay["challenges_finalized"] == []
    assert ledger_count() == ledger_after
    assert len(payments_by_key(att, case_id)) == 7

    # The fixed breach contract still sees the original NOT_FOUND p1 report;
    # only 甲's separate reward contract (follows corrections) pays B.
    events = _run_all_contracts(world, D201_1)
    _assert_rule(events["breach_fixed"], executed=False, value="NOT_ACCEPTED")
    _assert_rule(events["reward_follow"], executed=True, value="ACCEPTED")
    assert ledger_for_event(events["reward_follow"]["settlement_event_id"]) == [
        ("user:b", REWARD_AMOUNT),
        ("user:jia", -REWARD_AMOUNT),
    ]
    # 乙's 1,000,000 fee is not clawed back; no 5,000,000 breach payment happens.
    assert world.cash(YI) == BASE_CASH[YI] + RETAINER_FEE - TRAINING_FEE + CHAT_INTRO_FEE
    assert world.cash(JIA) == 810_000.0
    assert world.cash(B) == 869_000.0
    assert settlement_ledger(world.retainer_event) == [("user:jia", -1_000_000.0), ("user:yi", 1_000_000.0)]
    assert world.contractsv.get_contract(contract_id=world.contracts_by_role["breach_fixed"])["status"] == "ACTIVE"
    assert world.contractsv.get_contract(contract_id=world.contracts_by_role["reward_follow"])["status"] == "SETTLED"
    assert all(event["executed"] is False for event in rule_events(world.contracts_by_role["breach_fixed"]))
    # Old p1 report and the 6-period history are retained; only p1 got a v2.
    claims = att.list_claims(JIA, case_id, as_of=D201_1)
    assert len(claims) == 7
    assert sum(1 for c in claims if c["statement_kind"] == "CORRECTION") == 1
    assert att.get_claim(JIA, p1, as_of=D190)["conclusion"] == CONCLUSION_NOT_FOUND
    assert att.get_claim(JIA, p1, as_of=D190)["validity_status"] == CLAIM_ACTIVE

    # Credit history distinguishes the original reports, the review correction
    # and the responsibility-track challenge, with no motive/fraud label.
    history_before = credit_history(att, YI, YI, as_of=D190)
    assert history_before["summary"]["attestation"]["statements_by_conclusion"] == {"NOT_FOUND": 6}
    assert credit_records(history_before, record_type="challenge_ruling") == []
    history = credit_history(att, YI, YI, as_of=D201_1)
    assert history["summary"]["attestation"]["statements_by_conclusion"] == {
        "NOT_FOUND": 6,
        "FOUND": 1,
    }
    assert history["summary"]["attestation"]["challenges_by_ruling"] == {"OVERTURNED": 1}
    assert history["summary"]["attestation"]["judgment_overturned_by_review"] == 1
    assert_neutral_credit(history)
    _assert_no_motive_or_fraud_blob(history)
    assert credit_history(att, PUBLIC, YI, as_of=D201_1)["coverage"]["visible_record_count"] == 0


# ---------------------------------------------------------------------------
# A. C is final with no review liability
# ---------------------------------------------------------------------------


def _self_final_overrides():
    return {
        "max_challenges": 2,
        "deposit": CHALLENGE_DEPOSIT,
        "on_uphold": {
            "review_fee": 0.0,
            "review_fee_payer": "CHALLENGER",
            "forfeit_to_service": 0.0,
        },
        "on_overturn": {
            "review_fee": 0.0,
            "review_fee_payer": "SERVICE",
            "payout_amount": 0.0,
            "payout_to": "CHALLENGER",
            "client_share": 0.0,
        },
        "on_insufficient": {"review_fee": 0.0, "review_fee_payer": "SPLIT"},
    }


def test_a_self_final_agency_is_final_and_public_sees_only_disclosed_projection(env):
    world = build_monitoring_world(
        env,
        track=None,
        review_policy={"mode": "SELF_FINAL"},
        challenge_policy_overrides=_self_final_overrides(),
        guarantee_limit=0.0,
        responsibility_period_seconds=0,
        name="late-report-a",
    )
    att = world.attv
    case_id = world.case_id
    p1 = world.p1_claim_id
    case = att.get_case(JIA, case_id)
    assert case["mode"] == "PERIODIC" and case["reviewer_service_id"] is None
    assert case["policy"]["review"]["mode"] == "SELF_FINAL"
    assert case["responsibility_period_seconds"] == 0 and case["close_at"] == D210
    assert case["policy"]["challenge"]["late_evidence"] == {
        "allow": False,
        "track": "LATE_EVIDENCE",
    }
    assert case["guarantee_limit"] == 0.0 and case["guarantee_reserved"] == 0.0
    assert reservation(case_id) is None
    assert world.cash(C_BOND) == BOND_CASH and world.cash(C_OPERATING) == CERT_FEE
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE
    assert set(payments_by_key(att, case_id)) == {
        f"case:{case_id}:fee_escrow",
        f"case:{case_id}:fee_release",
    }

    # (1) An in-window challenge against a SELF_FINAL agency: recorded as
    #     NO_REVIEW, no deposit, no review, no adapter call, no ledger movement.
    ledger_before = ledger_count()
    calls_before = att.adapter_call_count(case_id=case_id)
    world.set_time(D85)
    early = att.submit_challenge(
        case_id=case_id,
        challenger_id=B,
        claim_id=p1,
        grounds="C 是终局认定人，但我仍应在期限内提出异议。",
        materials=[{"title": "B 的异议说明", "text": "C 的 p1 报告与我的线索不符。", "content": {"signals": ["compliant"]}}],
        request_key="a-early-challenge",
        now=D85,
    )
    early_id = early["challenge_id"]
    assert early["status"] == CHALLENGE_NO_REVIEW and early["final"] is True
    assert early["deposit_paid"] is False and early["deposit_amount"] == 0.0
    assert early["late_evidence"] is False
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE
    assert ledger_count() == ledger_before
    assert att.adapter_call_count(case_id=case_id) == calls_before == 6
    assert att.get_claim(JIA, p1, as_of=D85)["validity_status"] == CLAIM_ACTIVE
    assert len(att.list_claims(JIA, case_id, as_of=D85)) == 2  # only p0/p1 issued by day 85
    replay_early = att.submit_challenge(
        case_id=case_id,
        challenger_id=B,
        claim_id=p1,
        grounds="C 是终局认定人，但我仍应在期限内提出异议。",
        materials=[{"title": "B 的异议说明", "text": "C 的 p1 报告与我的线索不符。", "content": {"signals": ["compliant"]}}],
        request_key="a-early-challenge",
        now=D86,
    )
    assert replay_early["idempotent"] is True and replay_early["challenge_id"] == early_id
    assert replay_early["deposit_paid"] is False

    # (2) A day-200 filing is after the ordinary window and there is no
    #     responsibility/late-evidence track: LATE, no deposit, no review.
    world.set_time(D200)
    late = att.submit_challenge(
        case_id=case_id,
        challenger_id=B,
        claim_id=p1,
        grounds="迟到的证据：第 200 天才拿到付款记录。",
        materials=[{"title": "后来取得的材料", "text": "培训与付款记录。", "content": {"signals": ["violation"]}}],
        request_key="a-late-challenge",
        now=D200,
    )
    late_id = late["challenge_id"]
    assert late["status"] == CHALLENGE_LATE and late["final"] is True
    assert late["deposit_paid"] is False and late["deposit_amount"] == 0.0
    assert late["late_evidence"] is False
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE
    assert ledger_count() == ledger_before
    assert att.adapter_call_count(case_id=case_id) == 6
    challenges = {c["challenge_id"]: c for c in att.list_challenges(JIA, case_id)}
    assert set(challenges) == {early_id, late_id}
    assert challenges[late_id]["status"] == CHALLENGE_LATE
    assert challenges[early_id]["ruling_reason"].startswith("accepted terms make")

    # (3) No correction, no FOUND, no 5,000,000 breach payment, no reward:
    #     all three bound contracts stay NOT_ACCEPTED.
    events = _run_all_contracts(world, D200)
    for role in ("breach_fixed", "breach_follow", "reward_follow"):
        _assert_rule(events[role], executed=False, value="NOT_ACCEPTED")
    assert world.cash(JIA) == BASE_CASH[JIA] - RETAINER_FEE - CERT_FEE
    assert world.cash(YI) == BASE_CASH[YI] + RETAINER_FEE - TRAINING_FEE + CHAT_INTRO_FEE
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE
    assert len(att.list_claims(JIA, case_id)) == 6

    # (4) Public visibility: C's statement is not public until the client
    #     explicitly discloses it; the public projection has no working papers.
    for observer in (PUBLIC, OUTSIDER):
        with pytest.raises(AttestationNotFoundError):
            att.get_claim(observer, p1, as_of=D200)
    pack_id = world.pack["pack"]["pack_id"]
    # B's own purchased intel can be disclosed; C's assertion-only claim cannot.
    denied = world.evv.disclose(
        pack_id,
        actor_id=B,
        scope_type="PUBLIC",
        item_ids=[world.news_ids["item_claim"]],
        now=D200,
    )
    assert denied["status"] == "UNAUTHORIZED"
    assert world.evv.get_pack(pack_id, PUBLIC)["status"] == "UNAUTHORIZED"
    owned = world.evv.disclose(
        pack_id,
        actor_id=B,
        scope_type="PUBLIC",
        item_ids=[world.news_ids["item_owned"]],
        now=D200,
    )
    assert owned["ok"] is True and owned["disclosed_item_ids"] == [world.news_ids["item_owned"]]
    public_pack = world.evv.get_pack(pack_id, PUBLIC)
    assert public_pack["ok"] is True
    assert [item["item_id"] for item in public_pack["items"]] == [world.news_ids["item_owned"]]
    public_pack_text = texts(public_pack)
    for forbidden in ("内部工作假设", "我是培训项目内部人员", "培训报名表", "C 的原 p1 期报告"):
        assert forbidden not in public_pack_text

    disclosed = att.disclose_statement(claim_id=p1, actor_id=JIA, now=D200)
    assert disclosed["visibility"] == "PUBLIC" and disclosed["disclosed_at"] == D200
    public_claim = att.get_claim(PUBLIC, p1, as_of=D200)
    assert public_claim["conclusion"] == CONCLUSION_NOT_FOUND
    assert public_claim["statement_kind"] == "PERIOD_REPORT"
    assert "evidence_refs" not in public_claim and "materials" not in public_claim
    assert "policy" not in public_claim and "authorized_readers" not in public_claim
    public_blob = blob(public_claim)
    for secret in (world.news_ids["item_draft"], world.news_ids["item_informant"], "内部工作假设", "我是培训项目内部人员"):
        assert secret not in public_blob
    with pytest.raises(AttestationNotFoundError):
        att.get_claim(PUBLIC, p1, as_of=D199)
    # (5) No hidden freeze: A's case has no guarantee; cleanup/replay is inert.
    assert att.get_case(JIA, case_id)["guarantee_reserved"] == 0.0
    report = world.tick(D200)
    assert report["adapter_calls"] == 0
    assert world.cash(C_BOND) == BOND_CASH
    closing = world.tick(D211)
    assert any(item["case_id"] == case_id for item in closing["cases_closed"])
    assert att.get_case(JIA, case_id)["status"] == "CLOSED"
    assert world.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE


# ---------------------------------------------------------------------------
# D. C proactively corrects: old version and old payment never roll back
# ---------------------------------------------------------------------------


def test_d_proactive_correction_keeps_old_payment_and_new_contract_pays(env):
    world = setup_room(
        env,
        name="late-report-d",
        cash_overrides={YI: 8_000_000.0},
        bond_cash=0.0,
    )
    att = world.attv
    contracts = world.contractsv
    assert world.cash(JIA) == 2_000_000.0 and world.cash(YI) == 8_000_000.0
    assert world.cash(B) == 500_000.0 and world.cash(C_BOND) == 0.0

    zero_overrides = {
        "max_challenges": 1,
        "deposit": CHALLENGE_DEPOSIT,
        "on_uphold": {
            "review_fee": 0.0,
            "review_fee_payer": "CHALLENGER",
            "forfeit_to_service": 0.0,
        },
        "on_overturn": {
            "review_fee": 0.0,
            "review_fee_payer": "SERVICE",
            "payout_amount": 0.0,
            "payout_to": "CHALLENGER",
            "client_share": 0.0,
        },
        "on_insufficient": {"review_fee": 0.0, "review_fee_payer": "SPLIT"},
    }
    request = monitoring_request(
        mode="EXCEPTION",
        obs_start=D0,
        obs_end=D180,
        interval=None,
        fee=CERT_FEE,
        guarantee_limit=0.0,
        challenge_window_seconds=CHALLENGE_WINDOW,
        responsibility_period_seconds=0,
        track=None,
        challenge_policy_overrides=zero_overrides,
    )
    case_id = open_case_for(world, request=request, request_key="late-report-d-case", now=D0)
    assert world.cash(JIA) == 2_000_000.0 - CERT_FEE
    escrow = att.get_case(JIA, case_id)["escrow_account"]
    assert world.cash(escrow) == CERT_FEE
    assert reservation(case_id) is None

    # A misleading anonymous clue makes C issue FOUND at day 60 (its own
    # mistake).  The FOUND statement gates 乙 -> 甲 5,000,000 and pays.
    att.submit_material(
        case_id=case_id,
        actor_id=JIA,
        title="C 的初步材料（匿名线索）",
        text="匿名举报人称乙公司向竞争者提供技术支持；线索尚未核实。",
        content={"signals": ["violation"], "trigger": True},
        request_key="d-trigger",
        now=D0,
    )
    report = world.tick(D60)
    assert report["errors"] == [] and len(report["exception_reports"]) == 1
    original_claim = report["exception_reports"][0]["claim_id"]
    original = att.get_claim(JIA, original_claim, as_of=D60)
    assert original["conclusion"] == CONCLUSION_FOUND
    assert original["statement_kind"] == "OPINION"
    assert original["observation_start"] == D0 and original["observation_end"] == D60
    assert original["challengeable_until"] == D90
    assert world.cash(C_OPERATING) == CERT_FEE  # certification fee released, not refunded
    assert att.adapter_call_count(case_id=case_id) == 1

    breach_cid, _binding, _ref = create_bound_contract(
        world,
        case_id=case_id,
        role="breach_follow",
        follow=True,
        payer=YI,
        payee=JIA,
        amount=BREACH_AMOUNT,
        title="误报触发的违约赔偿（跟随更正）",
        now=D60,
        period_index=None,
        obs_start=D0,
        obs_end=D60,
    )
    old_event = run_bound_contract(world, "breach_follow", actor_id=YI, now=D60)
    _assert_rule(old_event, executed=True, value="ACCEPTED")
    old_settlement = old_event["settlement_event_id"]
    assert ledger_for_event(old_settlement) == [
        ("user:jia", BREACH_AMOUNT),
        ("user:yi", -BREACH_AMOUNT),
    ]
    assert world.cash(JIA) == 2_000_000.0 - CERT_FEE + BREACH_AMOUNT
    assert world.cash(YI) == 8_000_000.0 - BREACH_AMOUNT
    assert contracts.get_contract(contract_id=breach_cid)["status"] == "SETTLED"

    # 甲 authorises public disclosure of the original FOUND statement.
    disclosed = att.disclose_statement(claim_id=original_claim, actor_id=JIA, now=D90)
    assert disclosed["visibility"] == "PUBLIC" and disclosed["disclosed_at"] == D90
    assert att.get_claim(PUBLIC, original_claim, as_of=D90)["conclusion"] == CONCLUSION_FOUND

    # B supplies the corrective evidence (ordinary customer-support training)
    # and C proactively corrects on day 100: no challenge, no review, no
    # adapter call and no automatic ledger movement.
    correcting = att.submit_material(
        case_id=case_id,
        actor_id=B,
        title="B 的更正依据：课程为普通客户支持",
        text="课程大纲、签到表与讲师确认：该培训是普通客户支持培训，不涉及竞争情报。",
        content={"signals": ["compliant"]},
        request_key="d-corrective-material",
        now=D95,
    )
    correcting_id = correcting["material_id"]
    calls_before = att.adapter_call_count(case_id=case_id)
    ledger_before = ledger_count()
    world.set_time(D100)
    with pytest.raises(AttestationNotFoundError):
        att.correct_statement(
            case_id=case_id,
            actor_id=B,
            new_conclusion=CONCLUSION_NOT_FOUND,
            reason="B 无权更正 C 的声明",
            now=D100,
        )
    with pytest.raises(AttestationNotFoundError):
        att.correct_statement(
            case_id=case_id,
            actor_id=JIA,
            new_conclusion=CONCLUSION_NOT_FOUND,
            reason="甲方无权更正 C 的声明",
            now=D100,
        )
    correction = att.correct_statement(
        case_id=case_id,
        actor_id=C,
        new_conclusion=CONCLUSION_NOT_FOUND,
        reason="原报告依据的匿名线索被后续材料否定；课程实际为普通客户支持。",
        basis={"basis": "voluntary_correction", "trigger": "post_report_material"},
        evidence_refs=[correcting_id],
        request_key="d-correction",
        now=D100,
    )
    corrected_claim = correction["claim_id"]
    assert correction["version"] == 2 and correction["supersedes_claim_id"] == original_claim
    assert corrected_claim != original_claim
    assert att.adapter_call_count(case_id=case_id) == calls_before == 1
    assert ledger_count() == ledger_before  # a correction itself moves no money
    assert world.cash(JIA) == 2_000_000.0 - CERT_FEE + BREACH_AMOUNT
    assert world.cash(YI) == 8_000_000.0 - BREACH_AMOUNT
    assert world.cash(C_OPERATING) == CERT_FEE and world.cash(C_BOND) == 0.0
    assert world.cash(D_OPERATING) == 0.0

    # Append-only history: old row retained; old as_of sees FOUND as ACTIVE.
    old_after = att.get_claim(JIA, original_claim, as_of=D100)
    assert old_after["conclusion"] == CONCLUSION_FOUND
    assert old_after["validity_status"] == CLAIM_SUPERSEDED
    assert old_after["superseded_at"] == D100 and old_after["superseded_by_claim_id"] == corrected_claim
    new_view = att.get_claim(JIA, corrected_claim, as_of=D100)
    assert new_view["statement_kind"] == "CORRECTION" and new_view["version"] == 2
    assert new_view["conclusion"] == CONCLUSION_NOT_FOUND
    assert new_view["issuer_id"] == C and new_view["signer_id"] == f"{C}:officer"
    assert new_view["supersedes_claim_id"] == original_claim and new_view["corrects_claim_id"] == original_claim
    assert new_view["evidence_refs"] == [correcting_id]
    assert new_view["basis"]["basis"] == "voluntary_correction"
    assert new_view["basis"]["correction_reason"].startswith("原报告依据")
    assert new_view["root_claim_id"] == original_claim
    assert att.get_claim(JIA, original_claim, as_of=D70)["validity_status"] == CLAIM_ACTIVE
    with pytest.raises(AttestationNotFoundError):
        att.get_claim(JIA, corrected_claim, as_of=D99)
    assert len(att.list_claims(JIA, case_id, as_of=D70)) == 1
    assert len(att.list_claims(JIA, case_id, as_of=D100)) == 2
    assert att.get_case(JIA, case_id, as_of=D100)["current_claims"][original_claim] == corrected_claim

    # Old public view cannot see the future correction; new public view sees
    # the corrected conclusion without the working-paper reference.
    old_public = att.get_claim(PUBLIC, original_claim, as_of=D90)
    assert old_public["conclusion"] == CONCLUSION_FOUND
    assert old_public["validity_status"] == CLAIM_ACTIVE
    with pytest.raises(AttestationNotFoundError):
        att.get_claim(PUBLIC, corrected_claim, as_of=D99)
    new_public = att.get_claim(PUBLIC, corrected_claim, as_of=D100)
    assert new_public["conclusion"] == CONCLUSION_NOT_FOUND
    assert new_public["validity_status"] == CLAIM_ACTIVE
    assert "evidence_refs" not in new_public and "materials" not in new_public
    assert correcting_id not in blob(new_public)
    assert att.get_claim(PUBLIC, original_claim, as_of=D100)["validity_status"] == CLAIM_SUPERSEDED

    # Idempotency / conflict of the voluntary correction.
    replay = att.correct_statement(
        case_id=case_id,
        actor_id=C,
        new_conclusion=CONCLUSION_NOT_FOUND,
        reason="原报告依据的匿名线索被后续材料否定；课程实际为普通客户支持。",
        basis={"basis": "voluntary_correction", "trigger": "post_report_material"},
        evidence_refs=[correcting_id],
        request_key="d-correction",
        now=D100,
    )
    assert replay["idempotent"] is True and replay["claim_id"] == corrected_claim
    with pytest.raises(AttestationConflictError):
        att.correct_statement(
            case_id=case_id,
            actor_id=C,
            new_conclusion=CONCLUSION_NOT_FOUND,
            reason="不同理由",
            request_key="d-correction",
            now=D100,
        )

    # The old 5,000,000 payment is not reversed.  New compensation is a new
    # real contract/payment (甲 -> 乙 5,000,000 restitution), with a distinct
    # settlement event; no automatic clawback happened at correction time.
    assert ledger_for_event(old_settlement) == [
        ("user:jia", BREACH_AMOUNT),
        ("user:yi", -BREACH_AMOUNT),
    ]
    restitution_cid, restitution_event = pay_once(
        world,
        payer=JIA,
        payee=YI,
        amount=BREACH_AMOUNT,
        title="更正后返还（新合同/新支付）",
        now=D110,
    )
    assert ledger_count() == ledger_before + 2  # only the new payment's legs
    assert settlement_ledger(restitution_event) == [
        ("user:jia", -BREACH_AMOUNT),
        ("user:yi", BREACH_AMOUNT),
    ]
    assert world.cash(JIA) == 2_000_000.0 - CERT_FEE
    assert world.cash(YI) == 8_000_000.0
    assert contracts.get_contract(contract_id=restitution_cid)["status"] == "SETTLED"
    assert ledger_for_event(old_settlement) == [
        ("user:jia", BREACH_AMOUNT),
        ("user:yi", -BREACH_AMOUNT),
    ]
    # The correction changed no contract status or payment on its own; the old
    # breach contract still holds its recorded ACCEPTED execution evidence.
    assert contracts.get_contract(contract_id=breach_cid)["status"] == "SETTLED"
    old_evidence = rule_events(breach_cid)[0]["condition_evidence"]
    assert old_evidence["reads"][0]["value"] == "ACCEPTED"

    history_before = credit_history(att, YI, YI, as_of=D70)
    assert history_before["summary"]["attestation"]["statements_by_conclusion"] == {"FOUND": 1}
    assert history_before["summary"]["attestation"]["voluntary_corrections"] == 0
    history = credit_history(att, YI, YI, as_of=D100)
    assert history["summary"]["attestation"]["statements_by_conclusion"] == {
        "FOUND": 1,
        "NOT_FOUND": 1,
    }
    assert history["summary"]["attestation"]["voluntary_corrections"] == 1
    assert history["summary"]["attestation"]["judgment_overturned_by_review"] == 0
    assert history["summary"]["attestation"]["challenges_by_ruling"] == {}
    assert_neutral_credit(history)
    _assert_no_motive_or_fraud_blob(history)

    # Read-only/replay safety after the correction.
    calls_final = att.adapter_call_count(case_id=case_id)
    closed_view = _snapshot_economics(world, case_id)
    replay_tick = world.tick(D100)
    assert replay_tick["adapter_calls"] == 0
    assert _snapshot_economics(world, case_id) == closed_view
    assert att.adapter_call_count(case_id=case_id) == calls_final == 1
