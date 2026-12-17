"""正式房间验收：《第七份担保》（设计/23 §2、§4；复用旧夹具经济参数与断言）。

单一混合世界覆盖房间层最小必测链路：

* 玩家担保机构 ``agency:guarantor`` 经真实 ``POST /information/attestation/services``
  注册（零余额账户），由控制人自有资金经真实合约转入 15,000 保证金；
* 六笔前序担保：B1-B3 NO_OBJECTION、B4 EXCEPTION（真实 trigger 材料 → 生产
  调度自动出 NOT_FOUND → 挑战 → 自动复核更正 FOUND）、B5/B6 同刻并发挑战；
* 第七笔：请求 5,000 因真实可用保证金仅 2,500 被拒（409），
  ``allow_degrade_guarantee=true`` 后按 2,500 降级成交并真实预占；
* 09:15 生产调度自动执行还款规则：B1-B3 实际清偿、B4-B6 因资金被转出而真实
  违约；B7 于 10:37 违约；
* 10:30 的同一生产周期内：B1-B3 程序性 DEFAULT_PASS、B5/B6 两个并发挑战被
  独立复核 OVERTURNED 并共享同一保证金账户支付；B7 在 11:40 截止复核并支付；
* 离场：B7 挑战受理后调用 ``begin-exit``（新委托 503、既有案件仍被复核与支付），
  随后 ``complete-exit``；重复调用幂等；退出不移动资金；
* 重开：``restart_server`` 后服务仍 TERMINATED、旧案/声明/付款/余额保持且不再
  接受新委托；
* 多视角披露：控制人本人（7 案）、获授权客户 BANK（仅 B7）与 CREDITOR（仅
  B1-B6）、普通旁观者（PUBLIC_ONLY、无 case_id）、借款人本人（自己的违约与
  声明）；shared bond 的 total_exposure 显示 unknown 而不是 0。

边界：服务注册/保证金注资/贷款/委托/材料/证据/声明/挑战/信用/担保/退出全部走
HTTP 与真实生产调度（不调用 ``tick`` / ``review_challenge`` / ``run_rules``）。
私人新闻情报无生产 HTTP 路由，使用房间真实 ``NewsService`` 作输入种子；私信走
真实 HTTP ``/chat/pm*``。信息市场交易、公开声明披露、服务退出 INCOMPLETE 与
LATE 银行再挑战等旁支仍由旧单元/场景测试回归，本文件在记录中注明覆盖边界。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from room_scenario_support import room_env
from room_information_steps import (
    file_challenge,
    get_case,
    get_challenge,
    get_claim,
    get_credit,
    get_guarantees,
    list_claims,
    open_case,
    pay_once,
    submit_material,
)
from room_seventh_guarantee_support import (
    activate_loan,
    bootstrap_cast,
    case_payments,
    create_loan,
    create_loan_draft,
    fund_bond,
    open_prior_cases,
    register_guarantor,
    reservation,
    scenario_cash_total,
    seed_evidence_library,
)
from seventh_guarantee_fixture import (
    ACCOUNTS,
    BANK,
    BOND_ACCOUNT,
    BOND_ENDOWMENT,
    BORROWER_A,
    BORROWER_B,
    BORROWER_C,
    BORROWER_D,
    B4_AMOUNT,
    B7_AMOUNT,
    B7_GUARANTEE_GRANTED,
    B7_GUARANTEE_REQUESTED,
    CREDITOR,
    DEPOSIT,
    ENTERPRISE,
    FEE,
    INFORMANT,
    INVESTIGATOR,
    INVESTOR,
    LOAN_AMOUNT,
    MALLORY,
    OPENING_CASH,
    OPERATING_ACCOUNT,
    OPERATOR_ID,
    PRIOR_KEYS,
    RETAINER_PRICE,
    REVIEW_FEE,
    REVIEWER_ID,
    REVIEWER_OPERATING,
    SERVICE_ID,
    SUPPLIER,
    T_B4_CHALLENGE,
    T_B4_TRIGGER,
    T_B56_CHALLENGE,
    T_B7_CHALLENGE,
    T_B7_DEFAULT,
    T_B7_OBS_END,
    T_B7_OPEN,
    T_B7_TICK,
    T_DEADLINE_TICK,
    T_DIVERSION,
    T_EVIDENCE,
    T_OPEN,
    T_QUOTE,
    T_REPAY_DUE,
    guarantee_request,
)
from ifrontier.services.attestation_registry import (
    CHALLENGE_OVERTURNED,
    CLAIM_SUPERSEDED,
    CONCLUSION_DEFAULT_PASS,
    CONCLUSION_FOUND,
    CONCLUSION_NOT_FOUND,
)

T_BEGIN_EXIT = "2026-12-17T11:00:00+00:00"
T_AFTER_B4_REVIEW = "2026-12-17T09:17:00+00:00"
T_AFTER_B7 = "2026-12-17T11:42:00+00:00"
EXPECTED_FINAL_CASH = {
    BANK: 100_000.0 - B7_AMOUNT - FEE + (B7_GUARANTEE_GRANTED - REVIEW_FEE),
    CREDITOR: 98_900.0,
    OPERATOR_ID: 85_000.0,
    INVESTOR: 100_000.0,
    INVESTIGATOR: 100_200.0,
    ENTERPRISE: 0.0,
    BORROWER_A: 100_000.0,
    BORROWER_B: 100_000.0,
    BORROWER_C: 0.0,
    BORROWER_D: 0.0,
    SUPPLIER: 411_500.0,
    BOND_ACCOUNT: 6_000.0,
    OPERATING_ACCOUNT: 700.0,
    REVIEWER_OPERATING: 400.0,
    MALLORY: 100_000.0,
}


# ---------------------------------------------------------------------------
# tiny helpers
# ---------------------------------------------------------------------------


def _wait_challenge(
    env, room: str, actor: str, challenge_id: str, *, status: str, timeout: float = 35.0
) -> dict[str, Any]:
    def _check() -> dict[str, Any] | None:
        view = get_challenge(env, room, actor, challenge_id)
        return view if view.get("status") == status else None

    return env.wait_until(
        _check,
        timeout=timeout,
        description=f"challenge {challenge_id} status {status} (room {room})",
    )


def _payments_by_key(env, room: str, case_id: str) -> dict[str, dict[str, Any]]:
    return {row["payment_key"]: row for row in case_payments(env, room, case_id)}


def _active_reserved(env, room: str) -> float:
    return float(
        env.scalar(
            room,
            "SELECT COALESCE(SUM(amount - consumed_amount - released_amount), 0) "
            "FROM attestation_bond_reservations WHERE status = 'ACTIVE'",
        )
        or 0.0
    )


def _case_id_list(guarantee_body: Mapping[str, Any]) -> list[str]:
    return [str(item["case_id"]) for item in guarantee_body["guarantees"]["layers"]["registered"]["items"]]


# ---------------------------------------------------------------------------
# Scenario
# ---------------------------------------------------------------------------


def test_seven_guarantees_degrade_concurrent_exit_restart_and_disclosure(room_env):
    env = room_env
    room = env.create_room(tag="seventh")
    rec = env.record(name="room-seventh-guarantee", room=room)
    case_ids: list[str] = []
    b5_claim_id = ""
    b6_claim_id = ""
    try:
        # ------------------------------------------------------------------
        # 0) Cast, player agency registration, real bond funding
        # ------------------------------------------------------------------
        bootstrap_cast(env, room)
        assert env.cash(room, OPERATOR_ID) == OPENING_CASH
        register_guarantor(env, room)
        assert env.account_exists(room, BOND_ACCOUNT)
        assert env.account_exists(room, OPERATING_ACCOUNT)
        assert env.cash(room, BOND_ACCOUNT) == 0.0
        assert env.cash(room, OPERATING_ACCOUNT) == 0.0
        fund_bond(env, room)
        assert env.cash(room, OPERATOR_ID) == 85_000.0
        assert env.cash(room, BOND_ACCOUNT) == BOND_ENDOWMENT
        assert env.cash(room, OPERATING_ACCOUNT) == 0.0
        rec.step(
            actor=OPERATOR_ID,
            action="注册玩家担保机构 agency:guarantor（零余额 bond/operating），再用自有资金经真实合约转入 15,000 保证金",
            via="POST /information/attestation/services; /contracts/*",
            channel="player",
            result="operator=85,000; bond=15,000; operating=0; 新账户由注册创建（无凭空资金）",
        )

        # ------------------------------------------------------------------
        # 1) Six prior loans (real disbursement by production scheduler)
        # ------------------------------------------------------------------
        loan_specs = {
            "B1": (BORROWER_A, LOAN_AMOUNT),
            "B2": (BORROWER_A, LOAN_AMOUNT),
            "B3": (BORROWER_B, LOAN_AMOUNT),
            "B4": (BORROWER_C, B4_AMOUNT),
            "B5": (BORROWER_D, LOAN_AMOUNT),
            "B6": (BORROWER_D, LOAN_AMOUNT),
        }
        loans: dict[str, dict[str, Any]] = {}
        for index, key in enumerate(PRIOR_KEYS, start=1):
            borrower, amount = loan_specs[key]
            contract_id = create_loan(
                env,
                room,
                creditor=CREDITOR,
                borrower=borrower,
                amount=amount,
                repay_amount=amount,
                repay_after_seconds=900,
                title=f"第{index}笔担保贷款（{key}）",
                note=f"guaranteed loan {key}; repayment due 15 minutes after activation",
            )
            loans[key] = {"borrower": borrower, "amount": amount, "contract_id": contract_id}
        expected_after_disburse = {
            BORROWER_A: 100_000.0 + 2 * LOAN_AMOUNT,
            BORROWER_B: 100_000.0 + LOAN_AMOUNT,
            BORROWER_C: 100_000.0 + B4_AMOUNT,
            BORROWER_D: 100_000.0 + 2 * LOAN_AMOUNT,
        }
        for account, expected in expected_after_disburse.items():
            env.wait_for_cash(room, account, expected, timeout=35)
        for key in PRIOR_KEYS:
            env.wait_for_event(
                room,
                "CONTRACT_RULE_EXECUTED",
                contract_id=loans[key]["contract_id"],
                payload_match={"executed": True},
                timeout=35,
            )
        cases = open_prior_cases(env, room, loans, mixed=True)
        case_ids = [cases[key]["case_id"] for key in PRIOR_KEYS]
        for key in PRIOR_KEYS:
            case_view = get_case(env, room, OPERATOR_ID, cases[key]["case_id"])
            assert case_view["guarantee_limit"] == float(loans[key]["amount"])
            assert case_view["guarantee_reserved"] == float(loans[key]["amount"])
            assert reservation(env, room, cases[key]["case_id"])["status"] == "ACTIVE"
        assert _active_reserved(env, room) == 12_500.0
        assert env.cash(room, BOND_ACCOUNT) == 15_000.0
        rec.step(
            actor=CREDITOR,
            action="创建并激活 6 笔真实 RULES 贷款（B1-B6），向担保机构逐笔委托担保并接受报价",
            via="POST /contracts/*; POST /information/attestation/requests + /respond + /accept",
            channel="player",
            result="放款 6 笔共 12,500（生产调度自动执行 disburse）；6 案预占 12,500，可用 2,500；fee 6×100 托管",
        )

        # ------------------------------------------------------------------
        # 2) B4 EXCEPTION: real trigger material → production review
        # ------------------------------------------------------------------
        env.set_clock(room, T_B4_TRIGGER)
        trigger = submit_material(
            env,
            room,
            actor=CREDITOR,
            case_id=cases["B4"]["case_id"],
            title="债权人初步说明：借款方称将按期还款",
            text="借款方口头说明会按期还款；暂无进一步凭证。",
            content={"signals": ["compliant"], "trigger": True},
            request_key="b4-trigger",
        )
        assert trigger["status"] == "ACTIVE", trigger
        b4_initial_claims = env.wait_for_claim_count(
            room, 1, case_id=cases["B4"]["case_id"], timeout=35
        )
        env.wait_for_adapter_calls(room, 1, case_id=cases["B4"]["case_id"], timeout=35)
        b4_original_claim_id = str(b4_initial_claims[0]["claim_id"])
        b4_original = get_claim(env, room, OPERATOR_ID, b4_original_claim_id)
        assert b4_original["conclusion"] == CONCLUSION_NOT_FOUND
        assert b4_original["statement_kind"] == "OPINION"
        assert b4_original["version"] == 1
        rec.step(
            actor=CREDITOR,
            action="B4 EXCEPTION 案提交带 trigger 的初步说明材料",
            via="POST /information/attestation/cases/{B4}/materials",
            channel="player",
            result=f"生产认证周期自动调用离线适配器 1 次并签发 initial NOT_FOUND：{b4_original_claim_id}",
        )

        # ------------------------------------------------------------------
        # 3) B7: 5,000 refused → degraded to real available 2,500
        # ------------------------------------------------------------------
        env.set_clock(room, T_QUOTE)
        b7_loan = create_loan_draft(
            env,
            room,
            creditor=BANK,
            borrower=ENTERPRISE,
            amount=B7_AMOUNT,
            repay_amount=B7_AMOUNT,
            repay_after_seconds=5400,
            title="第七笔担保贷款（银行→企业）",
            note="seventh guaranteed loan; repayment due at 10:37",
        )
        assert env.cash(room, ENTERPRISE) == 100_000.0  # not disbursed yet

        def _b7_request(*, allow_degrade: bool) -> dict[str, Any]:
            return guarantee_request(
                subject_id=ENTERPRISE,
                object_ref=f"contract:{b7_loan}",
                guarantee_limit=B7_GUARANTEE_REQUESTED,
                mode="NO_OBJECTION",
                obs_start=T_QUOTE,
                obs_end=T_B7_OBS_END,
                challenge_window_seconds=3540,
                fee=FEE,
                payout_to="CLIENT",
                # Same result-liability policy for both the 5,000 request and the
                # real 2,500 degraded offer: payout 2,400 + review fee 100.
                payout_amount=B7_GUARANTEE_GRANTED - REVIEW_FEE,
                eligible=("PARTIES", INVESTIGATOR),
                authorized_readers=(INVESTIGATOR,),
                allowed_submitters=(INVESTIGATOR,),
                review_use_case_materials=True,
                allow_degrade_guarantee=allow_degrade,
            )

        full_request = _b7_request(allow_degrade=False)
        full_created = env.request(
            "POST",
            "/information/attestation/requests",
            room=room,
            actor=BANK,
            json={
                "service_id": SERVICE_ID,
                "request": full_request,
                "request_key": "b7-full-request",
            },
        ).json()
        assert full_created["status"] == "REQUESTED", full_created
        full_quote_id = str(full_created["quote_id"])
        refused = env.request(
            "POST",
            f"/information/attestation/requests/{full_quote_id}/respond",
            room=room,
            actor=OPERATOR_ID,
            expect=409,
            json={
                "decision": "ACCEPT",
                "note": "real bond capacity is insufficient",
                "request_key": "b7-full-respond",
            },
        )
        refusal_text = refused.text.lower()
        assert "2500" in refusal_text and "5000" in refusal_text, refused.text
        assert env.count(room, "attestation_cases") == 6  # no case opened by the refused 5,000 order

        degraded_request = _b7_request(allow_degrade=True)
        opened = open_case(
            env,
            room,
            actor=BANK,
            service_id=SERVICE_ID,
            operator=OPERATOR_ID,
            request=degraded_request,
            request_key="b7-degraded-request",
            accept_key="b7-degraded-accept-1",
        )
        offered = opened["offered"]
        assert offered["degraded"] is True
        assert offered["status"] == "OFFERED"
        b7_quote = env.request(
            "GET",
            f"/information/attestation/quotes/{opened['quote_id']}",
            room=room,
            actor=BANK,
        ).json()["quote"]
        assert b7_quote["terms"]["guarantee_limit"] == B7_GUARANTEE_GRANTED
        assert b7_quote["pricing"]["degraded_from"] == B7_GUARANTEE_REQUESTED
        assert b7_quote["pricing"]["bond_available_at_offer"] == 2_500.0
        assert "degraded from 5000.0 to 2500.0" in b7_quote["pricing"]["degrade_note"]
        b7_case = opened["case_id"]
        case_ids.append(b7_case)
        b7_case_view = get_case(env, room, OPERATOR_ID, b7_case)
        assert b7_case_view["guarantee_limit"] == B7_GUARANTEE_GRANTED
        assert b7_case_view["guarantee_reserved"] == B7_GUARANTEE_GRANTED
        assert reservation(env, room, b7_case)["status"] == "ACTIVE"
        assert _active_reserved(env, room) == 15_000.0
        assert env.cash(room, BOND_ACCOUNT) == 15_000.0
        # Accept replay is app-idempotent: same case, no second fee/reservation.
        replay_accept = env.request(
            "POST",
            f"/information/attestation/requests/{opened['quote_id']}/accept",
            room=room,
            actor=BANK,
            json={"request_key": "b7-degraded-accept-1"},
        ).json()
        assert replay_accept["case_id"] == b7_case
        assert env.count(room, "attestation_cases") == 7
        rec.step(
            actor=BANK,
            action="第七笔担保请求 5,000（真实保证金仅余 2,500）被拒；同条款 allow_degrade_guarantee=true 后按 2,500 成交",
            via="POST /information/attestation/requests + /respond(409) + /requests + /accept",
            channel="player",
            result=f"full 5,000 → 409（available 2500 / requested 5000）；degraded quote 2,500；case={b7_case}；7 案预占 15,000，可用 0",
        )

        # Activate B7 loan at 09:07; production scheduler disburses 5,000.
        env.set_clock(room, T_B7_OPEN)
        activate_loan(env, room, b7_loan, creditor=BANK, borrower=ENTERPRISE)
        env.wait_for_cash(room, ENTERPRISE, 105_000.0, timeout=35)
        env.wait_for_event(
            room,
            "CONTRACT_RULE_EXECUTED",
            contract_id=b7_loan,
            payload_match={"executed": True},
            timeout=35,
        )

        # ------------------------------------------------------------------
        # 4) 09:12 diversions + retainer; 09:15 repayments (B1-B3 paid, B4-B6 default)
        # ------------------------------------------------------------------
        env.set_clock(room, T_DIVERSION)
        sweep_amounts = {
            BORROWER_C: 102_500.0,
            BORROWER_D: 104_000.0,
            ENTERPRISE: 105_000.0,
        }
        for payer, expected_balance in sweep_amounts.items():
            balance = env.cash(room, payer)
            assert balance == expected_balance, (payer, balance)
            pay_once(
                env,
                room,
                payer=payer,
                payee=SUPPLIER,
                amount=balance,
                title=f"{payer} 将全部资金转付关联供应商（资金转出）",
                note="borrower transfers its full cash balance to the supplier",
            )
        _retainer_cid, retainer_event = pay_once(
            env,
            room,
            payer=CREDITOR,
            payee=INVESTIGATOR,
            amount=RETAINER_PRICE,
            title="担保追偿调查服务（债权人委托调查者）",
            note="real investigation income before the evidence pack",
        )
        assert env.cash(room, SUPPLIER) == 411_500.0
        assert env.cash(room, INVESTIGATOR) == 100_200.0

        env.set_clock(room, T_REPAY_DUE)
        for key in ("B1", "B2", "B3"):
            env.wait_for_contract_status(room, loans[key]["contract_id"], "SETTLED", timeout=35)
        for key in ("B4", "B5", "B6"):
            env.wait_for_contract_status(room, loans[key]["contract_id"], "DEFAULTED", timeout=35)
        assert env.contract(room, b7_loan)["status"] == "ACTIVE"
        assert env.cash(room, BORROWER_A) == 100_000.0
        assert env.cash(room, BORROWER_B) == 100_000.0
        assert env.cash(room, BORROWER_C) == 0.0
        assert env.cash(room, BORROWER_D) == 0.0
        assert len(env.events(room, member="contract.defaulted")) == 3
        rec.step(
            actor="system",
            action="09:12 三借款人全额转出、债权人支付调查费；09:15 生产调度执行六笔还款规则",
            via="POST /contracts/* 结算 + 生产 ContractRuleScheduler 规则批",
            channel="service",
            result="B1-B3 SETTLED（收回 6,000）；B4-B6 DEFAULTED（资金不足，真实违约）；B7 未到期仍 ACTIVE",
        )

        # ------------------------------------------------------------------
        # 5) B4 challenge → automatic production review → correction; repeat trigger
        # ------------------------------------------------------------------
        env.set_clock(room, T_B4_CHALLENGE)
        b4_filed = file_challenge(
            env,
            room,
            actor=CREDITOR,
            case_id=cases["B4"]["case_id"],
            claim_id=b4_original_claim_id,
            materials=[
                {
                    "title": "到期未还及资金流向",
                    "text": "还款日未收到任何还款；借款方将贷款资金支付给供应商。",
                    "content": {"signals": ["violation"]},
                }
            ],
            grounds="到期日未收到还款；借款方已把贷款资金转付供应商。",
            request_key="b4-challenge",
        )
        ch_b4 = str(b4_filed["challenge_id"])
        assert b4_filed["status"] == "OPEN" and b4_filed["deposit_paid"] is True
        assert float(b4_filed["deposit_amount"]) == DEPOSIT
        ch_b4_view = _wait_challenge(env, room, OPERATOR_ID, ch_b4, status=CHALLENGE_OVERTURNED)
        assert ch_b4_view["final"] is True
        assert ch_b4_view["deposit_status"] == "REFUNDED"
        assert ch_b4_view["ruling_detail"]["finance_settled"] is True
        assert ch_b4_view["ruling_detail"]["guarantee_consumed"] == 2_500.0
        assert ch_b4_view["ruling_detail"]["payout_amount"] == 2_400.0
        b4_claims = env.wait_for_claim_count(room, 2, case_id=cases["B4"]["case_id"], timeout=35)
        b4_after = get_case(env, room, OPERATOR_ID, cases["B4"]["case_id"])
        b4_correction_id = str(b4_after["current_claims"][b4_original_claim_id])
        b4_correction = get_claim(env, room, OPERATOR_ID, b4_correction_id)
        assert b4_correction["conclusion"] == CONCLUSION_FOUND
        assert b4_correction["statement_kind"] == "CORRECTION"
        assert int(b4_correction["version"]) == 2
        assert b4_correction["investigated"] is True
        b4_original_after = get_claim(env, room, OPERATOR_ID, b4_original_claim_id)
        assert b4_original_after["validity_status"] == CLAIM_SUPERSEDED
        assert b4_original_after["superseded_by_claim_id"] == b4_correction_id
        b4_pays = _payments_by_key(env, room, cases["B4"]["case_id"])
        assert set(b4_pays) == {
            f"case:{cases['B4']['case_id']}:fee_escrow",
            f"case:{cases['B4']['case_id']}:fee_release",
            f"challenge:{ch_b4}:deposit",
            f"challenge:{ch_b4}:deposit_refund",
            f"challenge:{ch_b4}:review_fee_service",
            f"challenge:{ch_b4}:guarantee_payout",
        }
        assert b4_pays[f"challenge:{ch_b4}:guarantee_payout"]["to_account"] == CREDITOR
        assert float(b4_pays[f"challenge:{ch_b4}:guarantee_payout"]["amount"]) == 2_400.0
        assert b4_pays[f"challenge:{ch_b4}:review_fee_service"]["to_account"] == REVIEWER_OPERATING
        assert float(b4_pays[f"challenge:{ch_b4}:review_fee_service"]["amount"]) == 100.0
        assert reservation(env, room, cases["B4"]["case_id"])["status"] == "CONSUMED"
        assert env.count(room, "attestation_adapter_calls") == 2
        rec.step(
            actor=CREDITOR,
            action="B4 挑战：生产调度自动复核（非手工 review），更正为 FOUND/CORRECTION v2；原声明保留但 SUPERSEDED",
            via="POST /information/attestation/cases/{B4}/challenges；复核由生产 tick 自动执行",
            channel="player",
            result=f"challenge={ch_b4} OVERTURNED；payout 2,400→CREDITOR；review_fee 100；deposit 300 退回；bond consumed 2,500",
        )

        # Repeated trigger on B4 after the review must be recorded but not open a
        # second opinion or call the adapter again.
        env.set_clock(room, T_AFTER_B4_REVIEW)
        repeated_trigger = submit_material(
            env,
            room,
            actor=CREDITOR,
            case_id=cases["B4"]["case_id"],
            title="重复触发材料：借款方承认资金转出",
            text="借款方再次确认资金已转付供应商，但未提出新的事实或证据。",
            content={"signals": ["violation"], "trigger": True},
            request_key="b4-trigger-second",
        )
        assert repeated_trigger["status"] == "ACTIVE", repeated_trigger
        env.wait_for_next_attestation_tick(room, timeout=35)
        assert env.count(room, "attestation_adapter_calls") == 2
        assert env.count(room, "attestation_claims", "case_id = ?", (cases["B4"]["case_id"],)) == 2
        rec.step(
            actor=CREDITOR,
            action="B4 复核后重复提交 trigger 材料",
            via="POST /information/attestation/cases/{B4}/materials",
            channel="player",
            result="材料记录成功，但不产生第二次意见/适配器调用/更正（重复触发幂等）",
        )

        # ------------------------------------------------------------------
        # 6) Evidence library (input seed + real HTTP chat/declarations/packs)
        # ------------------------------------------------------------------
        env.set_clock(room, T_EVIDENCE)
        evidence = seed_evidence_library(env, room, retainer_event_id=retainer_event)
        pack_prior_id = evidence["pack_prior"]["pack"]["pack_id"]
        pack_seventh_id = evidence["pack_seventh"]["pack"]["pack_id"]
        assert set(evidence["prior_items"]) == {"v_orig", "v_retell", "v_indep"}
        rec.step(
            actor=INVESTIGATOR,
            action="搜集私人情报/公开简报、真实私信、声明与三份证据包（前六笔/第七笔/公开简报）",
            via="NewsService 输入种子 + /chat/pm/* + /information/evidence/declarations|packs",
            channel="player",
            result=f"pack_prior={pack_prior_id}；pack_seventh={pack_seventh_id}；REVIEWER_ONLY 线人身份底稿与工作底稿 withheld",
        )

        # ------------------------------------------------------------------
        # 7) B5/B6 simultaneous challenges at 09:35 (both pending until 10:29)
        # ------------------------------------------------------------------
        env.set_clock(room, T_B56_CHALLENGE)
        signals_prior = {
            evidence["prior_items"]["v_orig"]: ["violation"],
            evidence["prior_items"]["v_retell"]: ["violation"],
            evidence["prior_items"]["v_indep"]: ["violation"],
        }
        investigator_before = env.cash(room, INVESTIGATOR)
        assert investigator_before == 100_200.0
        filed_b5 = file_challenge(
            env,
            room,
            actor=INVESTIGATOR,
            case_id=cases["B5"]["case_id"],
            pack_id=pack_prior_id,
            adapter_signals=signals_prior,
            grounds="迟到的举报：到期未还款的证据、独立来源与借款方虚假声明。",
            request_key="b5-challenge",
        )
        filed_b6 = file_challenge(
            env,
            room,
            actor=INVESTIGATOR,
            case_id=cases["B6"]["case_id"],
            pack_id=pack_prior_id,
            adapter_signals=signals_prior,
            grounds="迟到的举报：到期未还款的证据、独立来源与借款方虚假声明。",
            request_key="b6-challenge",
        )
        ch_b5 = str(filed_b5["challenge_id"])
        ch_b6 = str(filed_b6["challenge_id"])
        for filed in (filed_b5, filed_b6):
            assert filed["status"] == "OPEN" and filed["deposit_paid"] is True
            assert float(filed["deposit_amount"]) == DEPOSIT
        assert env.cash(room, INVESTIGATOR) == investigator_before - 2 * DEPOSIT
        # Same-key replay reuses the first response/challenge and charges no second deposit.
        replay_b5 = file_challenge(
            env,
            room,
            actor=INVESTIGATOR,
            case_id=cases["B5"]["case_id"],
            pack_id=pack_prior_id,
            adapter_signals=signals_prior,
            grounds="迟到的举报：到期未还款的证据、独立来源与借款方虚假声明。",
            request_key="b5-challenge",
        )
        assert replay_b5["challenge_id"] == ch_b5
        assert env.cash(room, INVESTIGATOR) == investigator_before - 2 * DEPOSIT
        assert env.count(room, "attestation_challenges") == 3  # B4, B5, B6
        assert env.count(room, "attestation_adapter_calls") == 2  # reviews wait for the deadline
        b5_view = get_challenge(env, room, INVESTIGATOR, ch_b5)
        assert b5_view["status"] == "OPEN" and b5_view["final"] is False
        rec.step(
            actor=INVESTIGATOR,
            action="B5 与 B6 在同一时刻提交同一证据包的挑战（各押金 300），B5 同键重放",
            via="POST /information/attestation/cases/{B5|B6}/challenges {pack_id, adapter_signals}",
            channel="player",
            result=f"b5={ch_b5}, b6={ch_b6} 均 OPEN；investigator={env.cash(room, INVESTIGATOR)}；未触发复核/适配器（NO_OBJECTION 等截止）",
        )

        # ------------------------------------------------------------------
        # 8) 10:30 deadline tick: B1-B3 DEFAULT_PASS, B5/B6 concurrent reviews, close
        # ------------------------------------------------------------------
        env.set_clock(room, T_DEADLINE_TICK)
        for key in ("B1", "B2", "B3"):
            pass_claims = env.wait_for_claim_count(room, 1, case_id=cases[key]["case_id"], timeout=35)
            pass_claim = get_claim(env, room, OPERATOR_ID, str(pass_claims[0]["claim_id"]))
            assert pass_claim["conclusion"] == CONCLUSION_DEFAULT_PASS
            assert pass_claim["statement_kind"] == "NO_OBJECTION_PASS"
            assert pass_claim["investigated"] is False
            assert int(pass_claim["version"]) == 1
        for key, ch_id in (("B5", ch_b5), ("B6", ch_b6)):
            view = _wait_challenge(env, room, OPERATOR_ID, ch_id, status=CHALLENGE_OVERTURNED)
            assert view["final"] is True
            assert view["deposit_status"] == "REFUNDED"
            assert view["ruling_detail"]["finance_settled"] is True
            assert view["ruling_detail"]["guarantee_consumed"] == 2_000.0
            assert view["ruling_detail"]["payout_amount"] == 1_900.0
            review_claims = env.wait_for_claim_count(room, 1, case_id=cases[key]["case_id"], timeout=35)
            review_claim = get_claim(env, room, OPERATOR_ID, str(review_claims[0]["claim_id"]))
            if key == "B5":
                b5_claim_id = str(review_claim["claim_id"])
            else:
                b6_claim_id = str(review_claim["claim_id"])
            assert review_claim["conclusion"] == CONCLUSION_FOUND
            assert review_claim["statement_kind"] == "OPINION"
            assert review_claim["issuer_id"] == REVIEWER_ID
            assert review_claim["investigated"] is True
            assert review_claim["basis"]["basis"] == "independent_review"
            pays = _payments_by_key(env, room, cases[key]["case_id"])
            assert pays[f"challenge:{ch_id}:guarantee_payout"]["to_account"] == CREDITOR
            assert float(pays[f"challenge:{ch_id}:guarantee_payout"]["amount"]) == 1_900.0
            assert pays[f"challenge:{ch_id}:review_fee_service"]["to_account"] == REVIEWER_OPERATING
            assert float(pays[f"challenge:{ch_id}:review_fee_service"]["amount"]) == 100.0
            assert reservation(env, room, cases[key]["case_id"])["status"] == "CONSUMED"
        for key in PRIOR_KEYS:
            env.wait_for_case_status(room, cases[key]["case_id"], "CLOSED", timeout=35)
        assert env.count(room, "attestation_adapter_calls") == 4  # B4 x2 + B5 + B6
        assert env.cash(room, INVESTIGATOR) == 100_200.0  # both deposits refunded
        assert env.cash(room, BOND_ACCOUNT) == 8_500.0  # 15,000 - 2,500 - 2,000 - 2,000
        assert _active_reserved(env, room) == 2_500.0  # only B7 remains reserved
        assert env.cash(room, OPERATING_ACCOUNT) == 600.0  # B1-B6 fees released
        assert env.cash(room, REVIEWER_OPERATING) == 300.0
        b7_before = get_case(env, room, OPERATOR_ID, b7_case)
        assert b7_before["status"] == "OPEN"
        assert env.count(room, "attestation_claims", "case_id = ?", (b7_case,)) == 0
        rec.step(
            actor="system",
            action="10:30 生产周期：B1-B3 程序性通过；B5/B6 两个并发挑战同周期独立复核 OVERTURNED 并各付 1,900；六案关闭",
            via="生产认证 tick + 共享保证金账户真实支付",
            channel="service",
            result="adapter_calls=4；bond=8,500（B7 仍预占 2,500，可用 6,000）；B7 尚未复核",
        )

        # ------------------------------------------------------------------
        # 9) B7 defaults at 10:37; challenge at 10:50; begin-exit at 11:00
        # ------------------------------------------------------------------
        env.set_clock(room, T_B7_DEFAULT)
        env.wait_for_contract_status(room, b7_loan, "DEFAULTED", timeout=35)
        assert len(env.events(room, member="contract.defaulted")) == 4
        assert env.cash(room, ENTERPRISE) == 0.0

        env.set_clock(room, T_B7_CHALLENGE)
        filed_b7 = file_challenge(
            env,
            room,
            actor=INVESTIGATOR,
            case_id=b7_case,
            pack_id=pack_seventh_id,
            adapter_signals={evidence["seventh_items"]["v_enterprise"]: ["violation"]},
            grounds="第七笔借款资金转付关联供应商，借款方虚假声明已按期还款。",
            request_key="b7-challenge",
        )
        ch_b7 = str(filed_b7["challenge_id"])
        assert filed_b7["status"] == "OPEN" and filed_b7["deposit_paid"] is True
        assert env.cash(room, INVESTIGATOR) == 99_900.0
        assert env.count(room, "attestation_adapter_calls") == 4
        assert get_case(env, room, OPERATOR_ID, b7_case)["status"] == "CHALLENGED"
        rec.step(
            actor=INVESTIGATOR,
            action="B7 于 10:50（截止 11:39 前）提交挑战与押金 300；B7 贷款已违约",
            via="POST /information/attestation/cases/{B7}/challenges",
            channel="player",
            result=f"challenge={ch_b7} OPEN；investigator=99,900；B7 案 CHALLENGED、无声明",
        )

        # Begin exit while B7 is still pending: existing cases must keep being
        # serviced; new orders must be refused (503); no money moves.
        env.set_clock(room, T_BEGIN_EXIT)
        cash_before_exit = {account: env.cash(room, account) for account in EXPECTED_FINAL_CASH}
        begin = env.request(
            "POST",
            f"/information/attestation/services/{SERVICE_ID}/begin-exit",
            room=room,
            actor=OPERATOR_ID,
            json={"note": "停止接受新担保，既有 B7 案继续处理", "request_key": "guarantor-begin-exit"},
        )
        begin_body = begin.json()
        assert begin_body["status"] == "EXITING"
        assert begin_body["result"]["status"] == "EXITING"
        assert begin_body["service"]["service_id"] == SERVICE_ID
        assert len(env.events(room, member="attestation.service_exiting")) == 1
        assert {account: env.cash(room, account) for account in EXPECTED_FINAL_CASH} == cash_before_exit
        # A new order is refused while EXITING.
        refused_new = env.request(
            "POST",
            "/information/attestation/requests",
            room=room,
            actor=BANK,
            expect=503,
            json={
                "service_id": SERVICE_ID,
                "request": degraded_request,
                "request_key": "after-begin-exit-request",
            },
        )
        assert refused_new.status_code == 503
        # Repeat begin-exit (same key and new key) is idempotent.
        begin_again = env.request(
            "POST",
            f"/information/attestation/services/{SERVICE_ID}/begin-exit",
            room=room,
            actor=OPERATOR_ID,
            json={"note": "停止接受新担保，既有 B7 案继续处理", "request_key": "guarantor-begin-exit"},
        )
        # Same request_key replays the first response through the app guard.
        assert begin_again.json()["status"] == "EXITING"
        assert begin_again.headers.get("idempotent-replayed") == "true"
        begin_new_key = env.request(
            "POST",
            f"/information/attestation/services/{SERVICE_ID}/begin-exit",
            room=room,
            actor=OPERATOR_ID,
            json={"note": "重复退出请求（新键）", "request_key": "guarantor-begin-exit-2"},
        ).json()
        assert begin_new_key["status"] == "EXITING" and begin_new_key["idempotent"] is True
        # Existing B7 case/challenge remain readable and are still pending.
        assert get_case(env, room, BANK, b7_case)["status"] == "CHALLENGED"
        assert get_challenge(env, room, INVESTIGATOR, ch_b7)["status"] == "OPEN"
        rec.step(
            actor=OPERATOR_ID,
            action="B7 挑战受理后开始退出（begin-exit）：新委托 503，既有 B7 案继续可读/待复核；重复退出幂等",
            via="POST /information/attestation/services/agency:guarantor/begin-exit",
            channel="player",
            result="status=EXITING；无资金移动（仅记录 service_exiting 事件）；B7 仍 CHALLENGED/待复核；5,000 新单 503",
        )

        # ------------------------------------------------------------------
        # 10) 11:40 B7 review while EXITING → OVERTURNED + payout to BANK
        # ------------------------------------------------------------------
        env.set_clock(room, T_B7_TICK)
        ch_b7_view = _wait_challenge(env, room, OPERATOR_ID, ch_b7, status=CHALLENGE_OVERTURNED)
        assert ch_b7_view["final"] is True
        assert ch_b7_view["deposit_status"] == "REFUNDED"
        assert ch_b7_view["ruling_detail"]["finance_settled"] is True
        assert ch_b7_view["ruling_detail"]["guarantee_consumed"] == 2_500.0
        assert ch_b7_view["ruling_detail"]["payout_amount"] == 2_400.0
        b7_claims = env.wait_for_claim_count(room, 1, case_id=b7_case, timeout=35)
        b7_claim = get_claim(env, room, OPERATOR_ID, str(b7_claims[0]["claim_id"]))
        assert b7_claim["conclusion"] == CONCLUSION_FOUND
        assert b7_claim["issuer_id"] == REVIEWER_ID
        assert b7_claim["investigated"] is True
        env.wait_for_case_status(room, b7_case, "CLOSED", timeout=35)
        b7_pays = _payments_by_key(env, room, b7_case)
        assert b7_pays[f"challenge:{ch_b7}:guarantee_payout"]["to_account"] == BANK
        assert float(b7_pays[f"challenge:{ch_b7}:guarantee_payout"]["amount"]) == 2_400.0
        assert b7_pays[f"challenge:{ch_b7}:deposit_refund"]["to_account"] == INVESTIGATOR
        assert float(b7_pays[f"challenge:{ch_b7}:deposit_refund"]["amount"]) == 300.0
        assert b7_pays[f"challenge:{ch_b7}:review_fee_service"]["to_account"] == REVIEWER_OPERATING
        assert float(b7_pays[f"challenge:{ch_b7}:review_fee_service"]["amount"]) == 100.0
        assert reservation(env, room, b7_case)["status"] == "CONSUMED"
        assert env.count(room, "attestation_adapter_calls") == 5
        assert env.cash(room, INVESTIGATOR) == 100_200.0
        assert env.cash(room, BOND_ACCOUNT) == 6_000.0
        assert env.cash(room, OPERATING_ACCOUNT) == 700.0
        assert env.cash(room, REVIEWER_OPERATING) == 400.0
        assert env.cash(room, BANK) == 97_300.0
        for account, expected in EXPECTED_FINAL_CASH.items():
            actual = env.cash(room, account)
            assert actual == expected, (account, actual, expected)
        assert scenario_cash_total(env, room, case_ids=case_ids) == 1_500_000.0
        rec.step(
            actor="system",
            action="11:40 B7 截止复核（服务 EXITING，既有案照常处理）：FOUND/OVERTURNED，支付 BANK 2,400、复核费 100、押金退回；B7 关闭",
            via="生产认证 tick + 共享保证金支付",
            channel="service",
            result="adapter_calls=5；bond=6,000；BANK=97,300；CREDITOR=98,900；总现金守恒 1,500,000",
        )

        # ------------------------------------------------------------------
        # 11) complete-exit, idempotency, TERMINATED; restart; still blocked
        # ------------------------------------------------------------------
        env.set_clock(room, T_AFTER_B7)
        cash_before_complete = {account: env.cash(room, account) for account in EXPECTED_FINAL_CASH}
        complete = env.request(
            "POST",
            f"/information/attestation/services/{SERVICE_ID}/complete-exit",
            room=room,
            actor=OPERATOR_ID,
            json={"note": "既有案件已全部处理完毕", "request_key": "guarantor-complete-exit"},
        ).json()
        assert complete["status"] == "TERMINATED"
        assert complete["result"]["status"] == "TERMINATED"
        complete_again = env.request(
            "POST",
            f"/information/attestation/services/{SERVICE_ID}/complete-exit",
            room=room,
            actor=OPERATOR_ID,
            json={"note": "既有案件已全部处理完毕", "request_key": "guarantor-complete-exit"},
        )
        assert complete_again.json()["status"] == "TERMINATED"
        assert complete_again.headers.get("idempotent-replayed") == "true"
        complete_new_key = env.request(
            "POST",
            f"/information/attestation/services/{SERVICE_ID}/complete-exit",
            room=room,
            actor=OPERATOR_ID,
            json={"note": "重复终态退出（新键）", "request_key": "guarantor-complete-exit-2"},
        ).json()
        assert complete_new_key["status"] == "TERMINATED"
        assert {account: env.cash(room, account) for account in EXPECTED_FINAL_CASH} == cash_before_complete
        assert env.cash(room, BOND_ACCOUNT) == 6_000.0
        assert env.cash(room, OPERATING_ACCOUNT) == 700.0
        assert env.cash(room, REVIEWER_OPERATING) == 400.0
        # TERMINATED refuses new orders and further begin-exit.
        env.request(
            "POST",
            "/information/attestation/requests",
            room=room,
            actor=BANK,
            expect=503,
            json={
                "service_id": SERVICE_ID,
                "request": degraded_request,
                "request_key": "after-complete-exit-request",
            },
        )
        env.request(
            "POST",
            f"/information/attestation/services/{SERVICE_ID}/begin-exit",
            room=room,
            actor=OPERATOR_ID,
            expect=409,
            json={"note": "terminated service cannot begin exit again", "request_key": "guarantor-begin-exit-3"},
        )
        rec.step(
            actor=OPERATOR_ID,
            action="完成退出（complete-exit）：status=TERMINATED；重复调用幂等；新委托 503；TERMINATED 后再 begin-exit 409",
            via="POST /information/attestation/services/agency:guarantor/complete-exit",
            channel="player",
            result="无资金移动；bond/operating/reviewer 仍 6,000/700/400",
        )

        # Restart the room after exit; TERMINATED and all settled state persist.
        restarted = env.restart_server()
        assert room in restarted
        env.assert_production_schedulers_running(room)
        env.assert_attestation_wired(room)
        env.wait_for_next_attestation_tick(room, timeout=35)
        env.observe_quiet(room, seconds=2.2)
        profile = env.request(
            "GET",
            f"/information/attestation/services/{SERVICE_ID}",
            room=room,
            actor=BANK,
        ).json()["service"]
        assert profile["status"] == "TERMINATED"
        env.request(
            "POST",
            "/information/attestation/requests",
            room=room,
            actor=BANK,
            expect=503,
            json={
                "service_id": SERVICE_ID,
                "request": degraded_request,
                "request_key": "after-restart-request",
            },
        )
        assert env.count(room, "attestation_adapter_calls") == 5
        assert env.cash(room, BOND_ACCOUNT) == 6_000.0
        for account, expected in EXPECTED_FINAL_CASH.items():
            assert env.cash(room, account) == expected, (account, env.cash(room, account), expected)
        # Old cases remain readable after restart; B7 payment per claim intact.
        assert get_case(env, room, BANK, b7_case)["status"] == "CLOSED"
        assert get_claim(env, room, BANK, str(b7_claims[0]["claim_id"]))["conclusion"] == CONCLUSION_FOUND
        rec.step(
            actor="system",
            action="退出完成后重启服务（停房+重建 client+重开）：服务仍 TERMINATED，旧案/声明/付款/余额保持",
            via="env.restart_server(); GET /information/attestation/services/{id}",
            channel="system",
            result="重启后新委托仍 503；adapter_calls=5；余额不变；B7 案仍可读",
        )

        # ------------------------------------------------------------------
        # 12) Multi-observer disclosure, unknown exposure, no scoring labels
        # ------------------------------------------------------------------
        adapter_before_reads = env.count(room, "attestation_adapter_calls")
        cash_before_reads = {account: env.cash(room, account) for account in EXPECTED_FINAL_CASH}

        # 12a) Operator/self: all 7 cases, shared bond aggregate, unknown exposure.
        op_credit = get_credit(env, room, OPERATOR_ID, SERVICE_ID)
        assert op_credit["view"]["scope"] != "PUBLIC"
        assert op_credit["coverage"]["public_only"] is False
        assert op_credit["summary"]["attestation"]["completed_cases"] == 7
        assert op_credit["summary"]["attestation"]["statements_by_conclusion"] == {
            "DEFAULT_PASS": 3,
            "FOUND": 4,
            "NOT_FOUND": 1,
        }
        assert op_credit["summary"]["attestation"]["challenges_by_ruling"] == {"OVERTURNED": 4}
        assert op_credit["summary"]["attestation"]["judgment_overturned_by_review"] == 1
        op_reg = op_credit["guarantees"]["layers"]["registered"]
        assert op_reg["status"] == "included"
        assert len(op_reg["items"]) == 7
        assert op_reg["nominal_limit_sum_included_items"] == 15_000.0
        assert op_credit["guarantees"]["total_exposure"]["status"] == "unknown"
        assert op_credit["guarantees"]["total_exposure"]["registered_nominal_limits_are_not_total_exposure"] is True
        op_unknown = {u["id"]: u for u in op_credit["unknowns"]}
        assert op_unknown["total_exposure"]["status"] == "unknown"
        assert op_unknown["intent_or_motive"]["status"] == "not_determined"
        op_blob = json.dumps(op_credit, ensure_ascii=False)
        for forbidden in ("FRAUDSTER", "DISHONEST", "INTENTIONAL_DECEPTION", "欺诈", "恶意", "动机"):
            assert forbidden not in op_blob, forbidden

        # 12b) Authorized clients: BANK sees only its B7; CREDITOR sees only B1-B6.
        bank_guarantees = get_guarantees(env, room, BANK, SERVICE_ID).json()
        assert bank_guarantees["selection"]["mode"] == "ALL_READABLE_FOR_SUBJECT"
        assert bank_guarantees["selection"]["included_case_ids"] == [b7_case]
        assert _case_id_list(bank_guarantees) == [b7_case]
        bank_blob = json.dumps(bank_guarantees, ensure_ascii=False)
        for prior_case in case_ids[:-1]:
            assert prior_case not in bank_blob
        assert "user:borrower_c" not in bank_blob
        env.request(
            "GET",
            f"/information/credit/{SERVICE_ID}/guarantees",
            room=room,
            actor=BANK,
            params={"case_ids": cases["B1"]["case_id"]},
            expect=404,
        )

        creditor_guarantees = get_guarantees(env, room, CREDITOR, SERVICE_ID).json()
        assert creditor_guarantees["selection"]["mode"] == "ALL_READABLE_FOR_SUBJECT"
        assert set(creditor_guarantees["selection"]["included_case_ids"]) == set(case_ids[:-1])
        creditor_blob = json.dumps(creditor_guarantees, ensure_ascii=False)
        assert b7_case not in creditor_blob
        assert "user:enterprise" not in creditor_blob

        # 12c) Ordinary observer: public-only, no case ids, unknown not zero.
        public_guarantees = get_guarantees(env, room, MALLORY, SERVICE_ID).json()
        assert public_guarantees["selection"]["mode"] == "PUBLIC_ONLY"
        assert public_guarantees["guarantees"]["layers"]["registered"]["items"] == []
        public_blob = json.dumps(public_guarantees, ensure_ascii=False)
        for marker in case_ids:
            assert marker not in public_blob
        assert "user:borrower_c" not in public_blob and "user:enterprise" not in public_blob
        assert public_guarantees["guarantees"]["total_exposure"]["status"] == "unknown"
        env.request(
            "GET",
            f"/information/credit/{SERVICE_ID}/guarantees",
            room=room,
            actor=MALLORY,
            params={"case_ids": cases["B5"]["case_id"]},
            expect=404,
        )
        public_credit = get_credit(env, room, MALLORY, SERVICE_ID)
        assert public_credit["view"]["scope"] == "PUBLIC"
        # Service lifecycle events (begin/complete exit) are public facts about
        # the service identity; no private case, claim, statement or evidence
        # may leak into the public view.
        assert public_credit["coverage"]["public_only"] is True
        assert public_credit["records"], "expected the two public exit lifecycle records"
        assert all(record.get("category") == "service_lifecycle" for record in public_credit["records"])
        public_credit_blob = json.dumps(public_credit["records"], ensure_ascii=False)
        private_markers = list(case_ids) + [
            b7_loan,
            b4_original_claim_id,
            b4_correction_id,
            b5_claim_id,
            b6_claim_id,
            str(b7_claims[0]["claim_id"]),
            "内部工作假设",
            "培训报名表",
        ]
        for marker in private_markers:
            assert marker not in public_credit_blob, marker
        assert public_credit["guarantees"]["total_exposure"]["status"] == "unknown"

        # 12d) Borrower self: own defaulted loan + own FOUND statement, no other cases.
        enterprise_credit = get_credit(env, room, ENTERPRISE, ENTERPRISE)
        ent_blob = json.dumps(enterprise_credit, ensure_ascii=False)
        assert b7_loan in ent_blob and b7_case in ent_blob
        for prior_case in case_ids[:-1]:
            assert prior_case not in ent_blob
        ent_total = (enterprise_credit.get("guarantees") or {}).get("total_exposure") or {}
        assert ent_total.get("status") in {None, "unknown"}
        ent_classes = {record["classification"] for record in enterprise_credit["records"]}
        assert "commitment_not_honored" in ent_classes or "contract_defaulted" in ent_classes

        # 12e) Service profile exposes aggregate bond coverage only (no case detail).
        assert profile["bond"] == {
            "bond_account": BOND_ACCOUNT,
            "bonded_cash": 6_000.0,
            "reserved": 0.0,
            "available": 6_000.0,
        }
        profile_blob = json.dumps(profile, ensure_ascii=False)
        for marker in case_ids:
            assert marker not in profile_blob
        assert "user:borrower_c" not in profile_blob and "user:enterprise" not in profile_blob

        # Read operations must not change economic state or call the adapter.
        assert env.count(room, "attestation_adapter_calls") == adapter_before_reads == 5
        assert {account: env.cash(room, account) for account in EXPECTED_FINAL_CASH} == cash_before_reads
        rec.step(
            actor="observe",
            action="多视角披露：本人 7 案；BANK 仅 B7；CREDITOR 仅 B1-B6；旁观者 PUBLIC_ONLY 无 case_id；借款人本人见自己的违约与声明；unknown 不为 0",
            via="GET /information/credit/{subject}; GET /information/credit/{service}/guarantees; GET services/{id}",
            channel="observe",
            result="权限/披露范围全部符合；total_exposure=unknown；无统一评分/动机标签；读取未触发经济变动或适配器",
        )

        assert env.write_retries == []
        env.assert_real_data_untouched()
        rec.extra(
            "旧场景参数与结果",
            {
                "opening_cash_per_account": OPENING_CASH,
                "accounts": len(ACCOUNTS),
                "bond_endowment": BOND_ENDOWMENT,
                "service_fee": FEE,
                "deposit": DEPOSIT,
                "review_fee": REVIEW_FEE,
                "b7_requested": B7_GUARANTEE_REQUESTED,
                "b7_granted": B7_GUARANTEE_GRANTED,
                "b7_uncovered_exposure": B7_AMOUNT - B7_GUARANTEE_GRANTED,
                "cases": {key: cases[key]["case_id"] for key in PRIOR_KEYS} | {"B7": b7_case},
                "b4_original_claim": b4_original_claim_id,
                "b4_correction_claim": b4_correction_id,
                "b5_claim": b5_claim_id,
                "b6_claim": b6_claim_id,
                "b7_claim": str(b7_claims[0]["claim_id"]),
                "challenges": {"B4": ch_b4, "B5": ch_b5, "B6": ch_b6, "B7": ch_b7},
                "exit": {"begin": begin_body["status"], "complete": complete["status"], "after_restart": profile["status"]},
                "final_cash": {account: env.cash(room, account) for account in EXPECTED_FINAL_CASH},
                "scenario_cash_total": scenario_cash_total(env, room, case_ids=case_ids),
                "adapter_calls": 5,
            },
        )
        docs = rec.save()
        assert Path(docs["markdown"]).exists() and Path(docs["json"]).exists()
    finally:
        rec.extra(
            "房间层覆盖边界",
            "本文件覆盖：7 笔担保/共享保证金与真实 5,000→2,500 降级、B4 EXCEPTION 与重复触发、"
            "B5/B6 同刻并发复核、B7 违约与复核、真实离场 begin/complete-exit、重启、多视角信用/担保与 "
            "unknown 敞口。未在房间层重复：信息市场证据包买卖/公开声明披露/服务退出 INCOMPLETE/"
            "银行 LATE 再挑战等旁支（由旧单元/场景测试回归）；as_of 历史切面由旧测试回归。",
        )
