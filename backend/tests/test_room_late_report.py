"""正式房间验收：迟到的举报（设计/23 §2、§4；复用旧夹具经济参数与断言）。

两条分支都在真实房间中经正式入口跑通：

* ``test_terminal_late_filing_is_rejected_without_deposit_or_review``
  —— 终局拒绝：普通挑战期已过的迟到材料在同一证据下被记录为 ``LATE``（final），
  不扣挑战保证金、不调用复核/离线适配器、不动保证金与既有付款；随后案件按约定
  责任期关闭并释放保证金额度。
* ``test_late_evidence_pursuit_pays_following_not_fixed_after_restart``
  —— 允许迟到追索：同一证据在已选择 ``late_evidence.allow=true`` 的 180 天
  监控案件里受理；受理后立即重启服务（真实停房/重开/重建 client），生产调度
  自动完成复核：原 p1 声明保留并标记 SUPERSEDED，更正版（version 2）为 FOUND；
  固定版合约不付款、跟随更正版与奖励合约各付一次；费用、保证金、押金、信用
  历史与披露范围按旧场景参数核对；重复投递/重复挑战/关案后挑战均幂等或被拒。

正式入口边界（与 ``room_scenario_support.py`` 一致）：

* 开房/资金/合约/认证委托/材料/证据包/声明/披露/挑战/信用/管理时钟均走 HTTP；
* 复核、签发、更正、结算与合约规则全部由真实生产调度驱动（不调用
  ``AttestationService.tick`` / ``review_challenge`` / ``run_rules``）；
* B 的私人情报与历史私信属于**输入种子**：私人新闻简报当前无生产 HTTP 路由，
  因此用房间真实 ``NewsService`` 建立初始卡/版本/私有投递/公开广播；私信走
  ``/chat/pm/open`` + ``/chat/pm/send``。种子不参与经济结果断言。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import quote

from room_scenario_support import EPOCH, day, iso, parse_dt, room_env
from room_information_steps import (
    bond_funding_contract,
    build_pack,
    cash_transfer,
    create_contract,
    declare,
    file_challenge,
    get_binding,
    get_case,
    get_challenge,
    get_claim,
    get_credit,
    get_guarantees,
    get_pack,
    list_claims,
    list_materials,
    open_case,
    pay_once,
    reference_evidence,
    submit_material,
)
from late_report_fixture import (
    B,
    BASE_CASH,
    BOND_CASH,
    BREACH_AMOUNT,
    C,
    C_BOND,
    C_OPERATING,
    CERT_FEE,
    CHALLENGE_DEPOSIT,
    CHALLENGE_WINDOW,
    CHAT_INTRO_FEE,
    D,
    D0,
    D30,
    D60,
    D90,
    D120,
    D150,
    D180,
    D200,
    D201,
    D360,
    D361,
    D_OPERATING,
    GUARANTEE_LIMIT,
    INFORMANT,
    INFORMANT2,
    INFORMANT3,
    JIA,
    OUTSIDER,
    OVERTURN_CLIENT_SHARE,
    OVERTURN_PAYOUT,
    OVERTURN_SERVICE_FEE,
    PERIOD_TICKS,
    REPORT_INTERVAL,
    REPORTER,
    RESPONSIBILITY,
    RETAINER_FEE,
    REWARD_AMOUNT,
    TARGET_OBS_END,
    TARGET_OBS_START,
    TARGET_PERIOD,
    TRAINING_FEE,
    YI,
    binding_for_period,
    monitoring_request,
)
from ifrontier.services import attestation_contract_refs as att_refs
from ifrontier.services import attestation_reference as reference
from ifrontier.services.attestation_registry import (
    CHALLENGE_LATE,
    CHALLENGE_NO_REVIEW,
    CHALLENGE_OVERTURNED,
    CLAIM_ACTIVE,
    CLAIM_SUPERSEDED,
    CONCLUSION_DEFAULT_PASS,
    CONCLUSION_FOUND,
    CONCLUSION_NOT_FOUND,
)

SPONSOR = "user:sponsor"
REFUSAL_BOND = 20_000.0
from room_late_report_support import (
    REFUSAL_BOND,
    REFUSAL_FEE,
    SPONSOR,
    _bootstrap_cast,
    _bound_contract,
    _binding_view,
    _build_evidence_pack,
    _case_escrow_account,
    _find_pack_item,
    _latest_pm_message_id,
    _payment_rows,
    _reservation,
    _seed_news_and_chat,
)



# ---------------------------------------------------------------------------
# 1. Terminal refusal: late filing after the ordinary window is LATE, final
# ---------------------------------------------------------------------------


def test_terminal_late_filing_is_rejected_without_deposit_or_review(room_env):
    env = room_env
    room = env.create_room(tag="late-refuse")
    rec = env.record(name="room-late-report-terminal-refusal", room=room)
    try:
        _bootstrap_cast(env, room, sponsor_cash=REFUSAL_BOND)
        rec.step(
            actor="system",
            action="开房并 bootstrap 全员（JIA/YI/B/旁观者/线人/赞助者）；赞助者真实转账 20,000 到默认机构保证金",
            via="POST /rooms; POST /players/bootstrap; POST /contracts/*",
            channel="player",
            result="真实房间启动；默认机构零余额起步",
        )

        bond_cid = bond_funding_contract(
            env,
            room,
            payer=SPONSOR,
            bond_account=C_BOND,
            amount=REFUSAL_BOND,
            title="无异议案件保证金注资（真实转账）",
        )
        assert env.cash(room, C_BOND) == REFUSAL_BOND
        assert env.cash(room, SPONSOR) == 0.0

        retainer_cid, retainer_event = pay_once(
            env,
            room,
            payer=JIA,
            payee=YI,
            amount=RETAINER_FEE,
            title="180 天不竞争承诺报酬",
        )
        assert env.cash(room, JIA) == BASE_CASH[JIA] - RETAINER_FEE
        assert env.cash(room, YI) == BASE_CASH[YI] + RETAINER_FEE

        zero_overrides = {
            "eligible": ["PARTIES"],
            "deposit": REFUSAL_FEE,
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
            mode="NO_OBJECTION",
            obs_start=D0,
            obs_end=D30,
            interval=None,
            fee=REFUSAL_FEE,
            guarantee_limit=REFUSAL_BOND,
            challenge_window_seconds=30 * 86_400,
            responsibility_period_seconds=150 * 86_400,
            track=None,
            challenge_policy_overrides=zero_overrides,
        )
        opened = open_case(
            env,
            room,
            actor=JIA,
            service_id=C,
            request=request,
            request_key="refusal-case",
        )
        case_id = opened["case_id"]
        escrow = _case_escrow_account(env, room, case_id)
        case_view = get_case(env, room, JIA, case_id)
        assert case_view["mode"] == "NO_OBJECTION"
        assert case_view["challenge_deadline"] == D60
        assert case_view["close_at"] == day(210)
        assert case_view["guarantee_reserved"] == REFUSAL_BOND
        assert case_view["policy"]["challenge"]["late_evidence"] == {
            "allow": False,
            "track": "LATE_EVIDENCE",
        }
        assert _reservation(env, room, case_id)["status"] == "ACTIVE"
        assert env.cash(room, JIA) == BASE_CASH[JIA] - RETAINER_FEE - REFUSAL_FEE
        assert env.cash(room, escrow) == REFUSAL_FEE
        rec.step(
            actor=JIA,
            action="委托默认机构 NO_OBJECTION 监控（观察 D0-D30，挑战截止 D60，无 late_evidence opt-in）",
            via="POST /information/attestation/requests + /accept",
            channel="player",
            result=f"case={case_id}; fee={REFUSAL_FEE} 托管; guarantee={REFUSAL_BOND} 预占; late_evidence.allow=False",
        )

        # Idle period: zero adapter calls, no statement.
        env.set_clock(room, D30)
        env.wait_for_attestation_tick(room, timeout=25)
        assert env.count(room, "attestation_adapter_calls") == 0
        assert env.count(room, "attestation_claims") == 0
        case_at_d30 = get_case(env, room, JIA, case_id)
        assert case_at_d30["status"] == "OPEN"
        assert case_at_d30["guarantee_reserved"] == REFUSAL_BOND
        assert env.cash(room, escrow) == REFUSAL_FEE

        # Deadline D60: DEFAULT_PASS without investigation or adapter call.
        env.set_clock(room, D60)
        deadline_claims = env.wait_for_claim_count(room, 1, case_id=case_id, timeout=25)
        pass_claim_id = str(deadline_claims[0]["claim_id"])
        pass_claim = get_claim(env, room, JIA, pass_claim_id)
        assert pass_claim["statement_kind"] == "NO_OBJECTION_PASS"
        assert pass_claim["conclusion"] == CONCLUSION_DEFAULT_PASS
        assert pass_claim["investigated"] is False
        assert pass_claim["version"] == 1
        assert env.count(room, "attestation_adapter_calls") == 0
        assert get_case(env, room, JIA, case_id)["status"] == "ISSUED"
        assert env.cash(room, C_OPERATING) == REFUSAL_FEE
        assert env.cash(room, escrow) == 0.0
        rec.step(
            actor="system",
            action="D30 空闲、D60 截止：生产认证周期在无有效挑战时签发 DEFAULT_PASS",
            via="生产 ContractRuleScheduler 认证 tick（now=None）",
            channel="service",
            result=f"claim={pass_claim_id}, DEFAULT_PASS v1, investigated=False, adapter_calls=0",
        )

        # Same evidence set as the late-pursuit branch, assembled before filing.
        news_ids = _seed_news_and_chat(
            env,
            room,
            at_clue=day(40),
            subject_statement="那批培训只是普通客户支持，我们从未向竞争者提供技术支持。",
            informant_statement="我是培训项目内部人员，报名表和讲师安排均由我经手。",
        )
        env.set_clock(room, day(50))
        training_cid, receipt_event = pay_once(
            env,
            room,
            payer=YI,
            payee=B,
            amount=TRAINING_FEE,
            title="技术培训服务采购（竞争情报与技术支持课程）",
        )
        assert env.cash(room, B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE
        pack = _build_evidence_pack(
            env,
            room,
            case_id=case_id,
            claim_id=pass_claim_id,
            receipt_event_id=receipt_event,
            news_ids=news_ids,
            at_pack=day(61),
            request_key="refusal-pack",
        )
        rec.step(
            actor=B,
            action="建立与允许迟到分支相同的证据：私人情报、真实培训付款、公开公告、私信、声明、证据包（含 REVIEWER_ONLY 与底稿）",
            via="NewsService 输入种子 + POST /chat/pm/* + /information/evidence/declarations|reference|packs",
            channel="player",
            result=f"pack={pack['pack_id']}; 11 items；底稿 withheld",
        )

        # Day 61 (after the D60 challenge deadline): late filing is LATE final.
        env.set_clock(room, day(61))
        ledger_before = env.count(room, "ledger_entries")
        b_cash_before = env.cash(room, B)
        bond_before = env.cash(room, C_BOND)
        d_op_before = env.cash(room, D_OPERATING)
        challenges_before = env.count(room, "attestation_challenges")
        late = file_challenge(
            env,
            room,
            actor=B,
            case_id=case_id,
            claim_id=pass_claim_id,
            pack_id=pack["pack_id"],
            adapter_signals={pack["item_v1"]: ["violation"]},
            grounds="我到第 61 天才取得付款记录，要求重新审查。",
            request_key="refusal-late-challenge",
        )
        assert late["status"] == CHALLENGE_LATE
        assert late["final"] is True
        assert late["deposit_paid"] is False
        assert float(late["deposit_amount"]) == 0.0
        assert late["late_evidence"] is False
        assert "challengeable deadline" in str(late["challenge"]["ruling_reason"]).lower()

        # Terminal refusal: no deposit, no review, no adapter call, no payout,
        # no guarantee consumption; the existing DEFAULT_PASS claim stands.
        assert env.cash(room, B) == b_cash_before
        assert env.cash(room, C_BOND) == bond_before == REFUSAL_BOND
        assert env.cash(room, D_OPERATING) == d_op_before == 0.0
        assert env.count(room, "ledger_entries") == ledger_before
        assert env.count(room, "attestation_challenges") == challenges_before + 1
        assert env.count(room, "attestation_adapter_calls") == 0
        assert [c["conclusion"] for c in list_claims(env, room, JIA, case_id)] == [
            CONCLUSION_DEFAULT_PASS
        ]
        assert _reservation(env, room, case_id)["status"] == "ACTIVE"
        assert get_case(env, room, JIA, case_id)["guarantee_reserved"] == REFUSAL_BOND
        rec.step(
            actor=B,
            action="D61（普通挑战截止后）用同一证据包对 DEFAULT_PASS 提出迟到挑战",
            via="POST /information/attestation/cases/{id}/challenges {pack_id,...}",
            channel="player",
            result=f"status=LATE final；deposit_paid=False；adapter_calls=0；bond/ledger/D_OPERATING 不变",
        )

        # Replay is idempotent; a new key against the closed challenge window is
        # a conflict rather than a second filing/deposit.
        replay = file_challenge(
            env,
            room,
            actor=B,
            case_id=case_id,
            claim_id=pass_claim_id,
            pack_id=pack["pack_id"],
            adapter_signals={pack["item_v1"]: ["violation"]},
            grounds="我到第 61 天才取得付款记录，要求重新审查。",
            request_key="refusal-late-challenge",
        )
        assert replay["challenge_id"] == late["challenge_id"]
        assert env.count(room, "attestation_challenges") == challenges_before + 1
        assert env.cash(room, B) == b_cash_before
        rec.step(
            actor=B,
            action="同 request_key 重放迟到挑战",
            via="POST /information/attestation/cases/{id}/challenges（应用幂等层）",
            channel="player",
            result="返回首次响应同一 challenge_id；无第二次存款/挑战记录",
        )

        # Bounded freeze: case closes at D211, guarantee is released (never consumed).
        env.set_clock(room, day(211))
        env.wait_for_case_status(room, case_id, "CLOSED", timeout=25)
        closed_case = get_case(env, room, JIA, case_id)
        assert closed_case["status"] == "CLOSED"
        assert closed_case["guarantee_reserved"] == 0.0
        reservation = _reservation(env, room, case_id)
        assert reservation["status"] == "RELEASED"
        assert float(reservation["consumed_amount"]) == 0.0
        assert float(reservation["released_amount"]) == REFUSAL_BOND
        assert env.cash(room, C_BOND) == REFUSAL_BOND
        assert env.cash(room, C_OPERATING) == REFUSAL_FEE
        assert env.cash(room, D_OPERATING) == 0.0
        assert env.cash(room, B) == b_cash_before
        assert [c["conclusion"] for c in list_claims(env, room, JIA, case_id)] == [
            CONCLUSION_DEFAULT_PASS
        ]
        rec.step(
            actor="system",
            action="D211 责任期结束：案件关闭并释放 20,000 保证金额度",
            via="生产认证 tick（关闭/释放）",
            channel="service",
            result="status=CLOSED; reservation=RELEASED(consumed=0, released=20000); bond 仍 20,000",
        )

        # Credit history: procedural pass only, no payout/overturn; public empty.
        self_credit = get_credit(env, room, YI, YI)
        assert self_credit["summary"]["attestation"]["statements_by_conclusion"] == {
            "DEFAULT_PASS": 1
        }
        assert self_credit["summary"]["attestation"]["judgment_overturned_by_review"] == 0
        # The terminal LATE filing is recorded but never reviewed.
        assert self_credit["summary"]["attestation"]["challenges_by_ruling"] == {"LATE": 1}
        public_credit = get_credit(env, room, OUTSIDER, YI)
        assert public_credit["coverage"]["visible_record_count"] == 0
        public_guarantees = get_guarantees(env, room, OUTSIDER, C)
        assert public_guarantees.json()["guarantees"]["layers"]["registered"]["items"] == []
        assert "case_id" not in json.dumps(
            public_guarantees.json()["guarantees"], ensure_ascii=False
        )
        rec.step(
            actor=B,
            action="核对信用/担保公开范围",
            via="GET /information/credit/{subject}; /information/credit/{service}/guarantees",
            channel="observe",
            result="self: DEFAULT_PASS×1, overturned=0；public: 0 records，无 case_id/保证金泄露",
        )

        # Production writes must serialize (BEGIN IMMEDIATE); no hidden retry.
        assert env.write_retries == []
        env.assert_real_data_untouched()
        rec.extra(
            "旧场景参数（终局拒绝分支）",
            {
                "JIA_initial": BASE_CASH[JIA],
                "YI_initial": BASE_CASH[YI],
                "B_initial": BASE_CASH[B],
                "retainer": RETAINER_FEE,
                "case_fee": REFUSAL_FEE,
                "bond_funded": REFUSAL_BOND,
                "guarantee_limit": REFUSAL_BOND,
                "training_fee": TRAINING_FEE,
                "challenge_deposit_override": REFUSAL_FEE,
                "result": "LATE final, deposit not paid, no review/adapter, bond unconsumed",
            },
        )
        docs = rec.save()
        assert Path(docs["markdown"]).exists() and Path(docs["json"]).exists()
    finally:
        rec.extra("正式入口说明", "经济/认证/证据/挑战全部 HTTP；签发/关闭/释放由生产调度自动完成。")


# ---------------------------------------------------------------------------
# 2. Late evidence pursuit: accept → restart → production review → contracts
# ---------------------------------------------------------------------------


def test_late_evidence_pursuit_pays_following_not_fixed_after_restart(room_env):
    env = room_env
    room = env.create_room(tag="late-pursue")
    rec = env.record(name="room-late-report-pursuit", room=room)
    try:
        _bootstrap_cast(env, room, sponsor_cash=BOND_CASH)
        bond_cid = bond_funding_contract(
            env,
            room,
            payer=SPONSOR,
            bond_account=C_BOND,
            amount=BOND_CASH,
            title="默认机构保证金注资（真实转账）",
        )
        assert env.cash(room, C_BOND) == BOND_CASH
        assert env.cash(room, SPONSOR) == 0.0
        rec.step(
            actor="system",
            action="开房、bootstrap 全员；赞助者经真实结算合约向默认机构保证金转入 2,000,000",
            via="POST /rooms; /players/bootstrap; /contracts/*",
            channel="player",
            result=f"bond={C_BOND} 2,000,000；默认机构其余账户仍为零",
        )

        # Day 0: retainer 1M, open the 180-day periodic monitoring case with
        # fee 50k, guarantee 200k, LATE_EVIDENCE opt-in, neutral intake material.
        retainer_cid, retainer_event = pay_once(
            env,
            room,
            payer=JIA,
            payee=YI,
            amount=RETAINER_FEE,
            title="180 天不竞争承诺报酬",
        )
        request = monitoring_request(
            track="LATE_EVIDENCE",
            max_challenges=1,
        )
        opened = open_case(
            env,
            room,
            actor=JIA,
            service_id=C,
            request=request,
            request_key="pursuit-case",
        )
        case_id = opened["case_id"]
        escrow = _case_escrow_account(env, room, case_id)
        neutral = submit_material(
            env,
            room,
            actor=JIA,
            case_id=case_id,
            title="C 的初步核验材料（乙方说明）",
            text="乙方说明：相关培训仅为普通客户支持，未向竞争者提供技术支持。",
            content={"note": "statement only; no decisive signal in the original materials"},
            request_key="pursuit-neutral-intake",
        )
        assert neutral["status"] == "ACTIVE", neutral
        case0 = get_case(env, room, JIA, case_id)
        assert case0["mode"] == "PERIODIC"
        assert case0["responsibility_period_seconds"] == RESPONSIBILITY
        assert case0["challenge_window_seconds"] == CHALLENGE_WINDOW
        assert case0["policy"]["challenge"]["late_evidence"] == {
            "allow": True,
            "track": "LATE_EVIDENCE",
        }
        assert case0["guarantee_reserved"] == GUARANTEE_LIMIT
        assert _reservation(env, room, case_id)["status"] == "ACTIVE"
        assert env.cash(room, JIA) == BASE_CASH[JIA] - RETAINER_FEE - CERT_FEE
        assert env.cash(room, escrow) == CERT_FEE
        rec.step(
            actor=JIA,
            action="支付 1,000,000 不竞争报酬后，委托 180 天 PERIODIC 核验（30 天报告、30 天挑战窗、150 天责任期、挑战押金 100,000、late_evidence=LATE_EVIDENCE）",
            via="POST /contracts/*; POST /information/attestation/requests + /accept; POST cases/{id}/materials",
            channel="player",
            result=f"case={case_id}; neutral intake={neutral['material_id']}; fee escrow 50,000; guarantee reserved 200,000",
        )

        # Periods D30..D180: production tick issues 6 NOT_FOUND reports; the
        # fixed/follow/reward contracts are created at D60 after p1 exists.
        claims_by_period: dict[int, str] = {}
        bound: dict[str, str] = {}
        p1 = ""
        for index, when in enumerate(PERIOD_TICKS):
            env.set_clock(room, when)
            issued = env.wait_for_claim_count(room, index + 1, case_id=case_id, timeout=30)
            env.wait_for_adapter_calls(room, index + 1, case_id=case_id, timeout=30)
            latest = sorted(issued, key=lambda r: (int(r.get("version") or 0), str(r["claim_id"])))
            claim_id = str(issued[-1]["claim_id"])
            # Re-read via HTTP: every original period report is NOT_FOUND.
            claim = get_claim(env, room, JIA, claim_id)
            assert claim["conclusion"] == CONCLUSION_NOT_FOUND, (index, claim)
            assert claim["statement_kind"] == "PERIOD_REPORT"
            claims_by_period[index] = claim_id
            if index == TARGET_PERIOD:
                p1 = claim_id
                assert claim["version"] == 1
                assert claim["challengeable_until"] == D90
                # Contracts binding C's p1 report: fixed (no corrections),
                # follow (accept corrections), reward (follow).
                bound["breach_fixed"], _ = _bound_contract(
                    env,
                    room,
                    case_id=case_id,
                    payer=YI,
                    payee=JIA,
                    amount=BREACH_AMOUNT,
                    title="违反不竞争承诺的约定赔偿（固定版 p1 报告）",
                    follow=False,
                )
                bound["breach_follow"], _ = _bound_contract(
                    env,
                    room,
                    case_id=case_id,
                    payer=YI,
                    payee=JIA,
                    amount=BREACH_AMOUNT,
                    title="违反不竞争承诺的约定赔偿（跟随更正）",
                    follow=True,
                )
                bound["reward_follow"], _ = _bound_contract(
                    env,
                    room,
                    case_id=case_id,
                    payer=JIA,
                    payee=B,
                    amount=REWARD_AMOUNT,
                    title="举报与证据奖励（跟随更正）",
                    follow=True,
                )
        assert len(claims_by_period) == 6 and p1 == claims_by_period[TARGET_PERIOD]
        assert p1
        # Fee was released on the first substantive report; never reversed later.
        assert env.cash(room, C_OPERATING) == CERT_FEE
        assert env.cash(room, escrow) == 0.0
        assert env.cash(room, C_BOND) == BOND_CASH
        assert env.cash(room, D_OPERATING) == 0.0
        env.wait_for_next_attestation_tick(room, timeout=25)
        # Before any correction, all three bound contracts are NOT accepted and
        # have paid nothing (the production scheduler has already evaluated them).
        before_fixed = _binding_view(env, room, YI, bound["breach_fixed"])
        before_follow = _binding_view(env, room, YI, bound["breach_follow"])
        assert before_fixed["accepted"] is False
        assert before_follow["accepted"] is False
        assert _binding_view(env, room, JIA, bound["reward_follow"])["accepted"] is False
        assert env.cash(room, JIA) == BASE_CASH[JIA] - RETAINER_FEE - CERT_FEE
        assert env.cash(room, YI) == BASE_CASH[YI] + RETAINER_FEE
        rec.step(
            actor="system",
            action="D30..D180：生产调度逐期签发 6 份 NOT_FOUND 报告；D60 后 3 份绑定 p1 的合约生效并被调度求值",
            via="生产认证 tick + ContractRuleScheduler 合约批（now=None）",
            channel="service",
            result="6×NOT_FOUND（adapter_calls=6）；fixed/follow/reward 均 NOT_ACCEPTED、未付款；C 运营账户 50,000",
        )

        # Evidence (same evidence set as the terminal-refusal branch).
        news_ids = _seed_news_and_chat(
            env,
            room,
            at_clue=D120,
            subject_statement="那批培训只是普通客户支持，我们从未向竞争者提供技术支持。",
            informant_statement="我是培训项目内部人员，报名表和讲师安排均由我经手。",
        )
        env.set_clock(room, D150)
        training_cid, receipt_event = pay_once(
            env,
            room,
            payer=YI,
            payee=B,
            amount=TRAINING_FEE,
            title="技术培训服务采购（竞争情报与技术支持课程）",
        )
        assert env.cash(room, B) == BASE_CASH[B] + TRAINING_FEE - CHAT_INTRO_FEE
        assert env.cash(room, YI) == BASE_CASH[YI] + RETAINER_FEE - TRAINING_FEE + CHAT_INTRO_FEE
        pack = _build_evidence_pack(
            env,
            room,
            case_id=case_id,
            claim_id=p1,
            receipt_event_id=receipt_event,
            news_ids=news_ids,
            at_pack=D200,
            request_key="pursuit-pack",
        )
        rec.step(
            actor=B,
            action="D120-D200：收集私人情报/公开公告/真实培训收据/私信/声明，构建 11 项证据包（REVIEWER_ONLY 1 项、底稿 withheld）",
            via="NewsService 输入种子 + 真实 HTTP /chat/pm/* + /information/evidence/*",
            channel="player",
            result=f"pack={pack['pack_id']}; 11 items；B 余额 {env.cash(room, B)}",
        )

        # D200: file the late challenge with the pack; the route submits the
        # pack's CASE-visible materials and the challenge atomically.
        env.set_clock(room, D200)
        b_before_filing = env.cash(room, B)
        adapter_before = env.count(room, "attestation_adapter_calls", "case_id = ?", (case_id,))
        ledger_before = env.count(room, "ledger_entries")
        filed = file_challenge(
            env,
            room,
            actor=B,
            case_id=case_id,
            claim_id=p1,
            pack_id=pack["pack_id"],
            adapter_signals={
                pack["item_v1"]: ["violation"],
                pack["item_v3"]: ["violation"],
                pack["item_receipt"]: ["violation"],
            },
            grounds="迟到的举报：培训、真实付款与乙的虚假陈述。",
            request_key="pursuit-challenge",
        )
        challenge_id = str(filed["challenge_id"])
        assert filed["status"] == "OPEN"
        assert filed["late_evidence"] is True and filed["track"] == "LATE_EVIDENCE"
        assert filed["deposit_paid"] is True
        assert float(filed["deposit_amount"]) == CHALLENGE_DEPOSIT
        detail = filed["challenge"]["ruling_detail"]
        assert detail["late_evidence"] is True and detail["track"] == "LATE_EVIDENCE"
        assert detail["filed_after_challengeable_until"] is True
        assert detail["finance_settled"] is False
        assert env.cash(room, B) == b_before_filing - CHALLENGE_DEPOSIT
        assert env.cash(room, escrow) == CHALLENGE_DEPOSIT
        assert env.count(room, "attestation_adapter_calls", "case_id = ?", (case_id,)) == adapter_before == 6
        assert env.count(room, "ledger_entries") == ledger_before + 2
        rec.step(
            actor=B,
            action="D200：以证据包对 p1 报告提起迟到挑战（押金 100,000 真实托管）",
            via="POST /information/attestation/cases/{id}/challenges {pack_id, claim_id, adapter_signals}",
            channel="player",
            result=f"challenge={challenge_id} OPEN; late_evidence=True; track=LATE_EVIDENCE; deposit=100,000; adapter_calls 仍 6",
        )

        # Read scopes for the submitted working papers: B sees reviewer-only,
        # JIA/YI (case parties) never see reviewer-only or the withheld draft.
        b_materials = list_materials(env, room, B, case_id, include_content=True)
        jia_materials = list_materials(env, room, JIA, case_id, include_content=True)
        yi_materials = list_materials(env, room, YI, case_id, include_content=True)
        b_blob = json.dumps(b_materials, ensure_ascii=False)
        jia_blob = json.dumps(jia_materials, ensure_ascii=False)
        yi_blob = json.dumps(yi_materials, ensure_ascii=False)
        assert "我是培训项目内部人员" in b_blob  # B/REVIEWER may see the protected source
        assert "我是培训项目内部人员" not in jia_blob and "我是培训项目内部人员" not in yi_blob
        assert "内部工作假设" not in b_blob and "内部工作假设" not in jia_blob
        assert pack["item_draft"] not in {m["material_id"] for m in b_materials}
        assert {m["material_id"] for m in jia_materials} <= {m["material_id"] for m in b_materials}
        # Outsider cannot enumerate the case, its materials or the pack.
        assert env.request(
            "GET", f"/information/attestation/cases/{case_id}/materials", room=room, actor=OUTSIDER, expect=404
        ).status_code == 404
        assert get_pack(env, room, OUTSIDER, pack["pack_id"], expect=404).status_code == 404
        rec.step(
            actor="observe",
            action="核对证据材料权限：B 可见 REVIEWER_ONLY 底稿；JIA/YI 不可见线人身份与工作底稿；旁观者 404",
            via="GET /information/attestation/cases/{id}/materials; GET /information/evidence/packs/{id}",
            channel="observe",
            result=f"materials: B={len(b_materials)}, JIA={len(jia_materials)}, YI={len(yi_materials)}; no private leak",
        )

        # Restart immediately after acceptance (before/while the production
        # review cycle runs).  Stops all rooms, drops the TestClient, reactivates.
        challenge_before_restart = get_challenge(env, room, B, challenge_id)
        restarted = env.restart_server()
        assert room in restarted
        env.assert_production_schedulers_running(room)
        env.assert_attestation_wired(room)
        rec.step(
            actor="system",
            action="挑战受理后立即重启服务（真实停房 + 重建 client + 重开）",
            via="env.restart_server(): POST /rooms/{id}/close -> POST /rooms/{id}/activate",
            channel="system",
            result=f"restart 前 challenge.status={challenge_before_restart['status']}；时钟/押金/声明/材料持久化",
        )

        # Production tick reviews the late challenge, issues the CORRECTION,
        # and then evaluates the bound contracts in the same cycle chain.
        env.wait_for_claim_count(room, 7, case_id=case_id, timeout=40)
        env.wait_for_adapter_calls(room, 7, case_id=case_id, timeout=40)
        ruled = env.wait_until(
            lambda: (
                get_challenge(env, room, B, challenge_id)
                if get_challenge(env, room, B, challenge_id)["status"] == CHALLENGE_OVERTURNED
                else None
            ),
            timeout=40,
            description="late challenge overturned by production review",
        )
        assert ruled["final"] is True
        assert ruled["deposit_status"] == "REFUNDED"
        assert ruled["ruling_detail"]["finance_settled"] is True
        assert ruled["ruling_detail"]["late_evidence"] is True
        assert ruled["ruling_detail"]["track"] == "LATE_EVIDENCE"
        assert ruled["ruling_detail"]["guarantee_consumed"] == GUARANTEE_LIMIT

        all_claims = list_claims(env, room, JIA, case_id)
        assert len(all_claims) == 7
        case_after = get_case(env, room, JIA, case_id)
        new_claim_id = str(case_after["current_claims"][p1])
        if ruled.get("ruling_detail", {}).get("new_claim_id"):
            assert str(ruled["ruling_detail"]["new_claim_id"]) == new_claim_id
        assert new_claim_id and new_claim_id != p1
        old_claim = get_claim(env, room, JIA, p1)
        new_claim = get_claim(env, room, JIA, new_claim_id)
        assert old_claim["conclusion"] == CONCLUSION_NOT_FOUND
        assert old_claim["validity_status"] == CLAIM_SUPERSEDED
        assert old_claim["superseded_by_claim_id"] == new_claim_id
        assert new_claim["statement_kind"] == "CORRECTION"
        assert int(new_claim["version"]) == 2
        assert new_claim["conclusion"] == CONCLUSION_FOUND
        assert new_claim["issuer_id"] == D
        assert new_claim["supersedes_claim_id"] == p1
        assert new_claim["period_index"] == TARGET_PERIOD
        assert new_claim["observation_start"] == TARGET_OBS_START
        assert new_claim["observation_end"] == TARGET_OBS_END
        assert new_claim["basis"]["late_evidence"] is True
        assert new_claim["root_claim_id"] == p1
        assert case_after["current_claims"][p1] == new_claim_id
        assert case_after["guarantee_reserved"] == 0.0
        rec.step(
            actor="system",
            action="重启后生产调度复核迟到挑战：更正 p1，保留原版（SUPERSEDED），新版本 v2 CORRECTION/FOUND",
            via="生产认证 tick 自动 review（非手工 review_challenge）",
            channel="service",
            result=f"challenge={challenge_id} OVERTURNED final；old p1 SUPERSEDED→{new_claim_id}；adapter_calls=7",
        )

        # Real settlement: deposit refunded, bond payout/client share/review fee.
        pays = {row["payment_key"]: row for row in _payment_rows(env, room, case_id)}
        expected_keys = {
            f"case:{case_id}:fee_escrow",
            f"case:{case_id}:fee_release",
            f"challenge:{challenge_id}:deposit",
            f"challenge:{challenge_id}:deposit_refund",
            f"challenge:{challenge_id}:review_fee_service",
            f"challenge:{challenge_id}:guarantee_payout",
            f"challenge:{challenge_id}:client_share",
        }
        assert set(pays) == expected_keys, sorted(pays)
        assert pays[f"challenge:{challenge_id}:deposit"]["from_account"] == B
        assert float(pays[f"challenge:{challenge_id}:deposit"]["amount"]) == CHALLENGE_DEPOSIT
        assert pays[f"challenge:{challenge_id}:deposit"]["to_account"] == escrow
        assert pays[f"challenge:{challenge_id}:deposit_refund"]["to_account"] == B
        assert pays[f"challenge:{challenge_id}:guarantee_payout"]["from_account"] == C_BOND
        assert pays[f"challenge:{challenge_id}:guarantee_payout"]["to_account"] == B
        assert float(pays[f"challenge:{challenge_id}:guarantee_payout"]["amount"]) == OVERTURN_PAYOUT
        assert pays[f"challenge:{challenge_id}:client_share"]["to_account"] == JIA
        assert float(pays[f"challenge:{challenge_id}:client_share"]["amount"]) == OVERTURN_CLIENT_SHARE
        assert pays[f"challenge:{challenge_id}:review_fee_service"]["to_account"] == D_OPERATING
        assert float(pays[f"challenge:{challenge_id}:review_fee_service"]["amount"]) == OVERTURN_SERVICE_FEE
        assert env.cash(room, escrow) == 0.0
        assert env.cash(room, C_BOND) == BOND_CASH - GUARANTEE_LIMIT
        assert env.cash(room, C_OPERATING) == CERT_FEE
        assert env.cash(room, D_OPERATING) == OVERTURN_SERVICE_FEE
        reservation = _reservation(env, room, case_id)
        assert reservation["status"] == "CONSUMED"
        assert float(reservation["consumed_amount"]) == GUARANTEE_LIMIT
        assert float(reservation["released_amount"]) == 0.0
        rec.step(
            actor="system",
            action="核对挑战结算：押金退回、保证金支付 120,000/客户分成 60,000/复核费 20,000；预占 200,000 消费",
            via="生产 tick 结算 + DB/HTTP 核验",
            channel="service",
            result="bond 1,800,000；D_OPERATING 20,000；escrow 0；reservation CONSUMED",
        )

        # Bound contracts: fixed stays NOT_ACCEPTED / ACTIVE; follow + reward
        # pay once each from the real never-rolled-back ledger.
        for role, actor in (
            ("breach_follow", YI),
            ("reward_follow", JIA),
        ):
            event = env.wait_for_event(
                room,
                "CONTRACT_RULE_EXECUTED",
                contract_id=bound[role],
                payload_match={"executed": True},
                timeout=30,
            )
            assert event["payload"].get("executed") is True
        env.wait_for_contract_status(room, bound["breach_follow"], "SETTLED", timeout=25)
        env.wait_for_contract_status(room, bound["reward_follow"], "SETTLED", timeout=25)
        fixed_contract = env.contract(room, bound["breach_fixed"])
        assert fixed_contract["status"] == "ACTIVE"
        fixed_executed = [
            e for e in env.rule_events(room, bound["breach_fixed"]) if e["payload"].get("executed") is True
        ]
        assert fixed_executed == []
        follow_events = [
            e for e in env.rule_events(room, bound["breach_follow"]) if e["payload"].get("executed") is True
        ]
        reward_events = [
            e for e in env.rule_events(room, bound["reward_follow"]) if e["payload"].get("executed") is True
        ]
        assert len(follow_events) == 1 and len(reward_events) == 1
        follow_settlement = env.ledger(
            room, event_id=str(follow_events[0]["payload"]["settlement_event_id"])
        )
        assert sorted((r["account_id"], r["delta"]) for r in follow_settlement) == sorted(
            [(YI, -BREACH_AMOUNT), (JIA, BREACH_AMOUNT)]
        )
        reward_settlement = env.ledger(
            room, event_id=str(reward_events[0]["payload"]["settlement_event_id"])
        )
        assert sorted((r["account_id"], r["delta"]) for r in reward_settlement) == sorted(
            [(JIA, -REWARD_AMOUNT), (B, REWARD_AMOUNT)]
        )
        # Final old-scenario balances.
        assert env.cash(room, JIA) == 5_810_000.0
        assert env.cash(room, YI) == 1_951_000.0
        assert env.cash(room, B) == 869_000.0
        assert env.cash(room, C_BOND) == 1_800_000.0
        assert env.cash(room, D_OPERATING) == 20_000.0
        assert env.cash(room, C_OPERATING) == 50_000.0
        assert env.cash(room, SPONSOR) == 0.0
        # Binding read: follow accepted FOUND; fixed not accepted.
        after_fixed = _binding_view(env, room, YI, bound["breach_fixed"])
        after_follow = _binding_view(env, room, YI, bound["breach_follow"])
        assert after_fixed["accepted"] is False
        assert after_follow["accepted"] is True
        assert after_follow["conclusion"] == CONCLUSION_FOUND
        assert after_follow["followed_corrections"] is True
        assert after_follow["claim_id"] == new_claim_id
        rec.step(
            actor="system",
            action="核对绑定合约：固定版仍 ACTIVE/NOT_ACCEPTED 不付款；跟随版与奖励合约各付一次（5,000,000 / 200,000）",
            via="生产合约调度 + GET /information/contracts/{id}/attestation-bindings",
            channel="service",
            result="JIA 5,810,000；YI 1,951,000；B 869,000；follow SETTLED, fixed ACTIVE",
        )

        # Replay / repeated delivery checks at D201: same filing key is
        # idempotent; a fresh key against the superseded p1 is NO_REVIEW with no
        # deposit; a challenge against the active correction is rejected (409).
        env.set_clock(room, D201)
        ledger_after_settle = env.count(room, "ledger_entries")
        replay = file_challenge(
            env,
            room,
            actor=B,
            case_id=case_id,
            claim_id=p1,
            pack_id=pack["pack_id"],
            adapter_signals={
                pack["item_v1"]: ["violation"],
                pack["item_v3"]: ["violation"],
                pack["item_receipt"]: ["violation"],
            },
            grounds="迟到的举报：培训、真实付款与乙的虚假陈述。",
            request_key="pursuit-challenge",
        )
        assert replay["challenge_id"] == challenge_id
        assert env.count(room, "attestation_challenges", "case_id = ?", (case_id,)) == 1
        assert env.count(room, "ledger_entries") == ledger_after_settle
        assert env.count(room, "attestation_adapter_calls", "case_id = ?", (case_id,)) == 7

        repeated = file_challenge(
            env,
            room,
            actor=B,
            case_id=case_id,
            claim_id=p1,
            materials=[
                {
                    "title": "再次提交同一批证据",
                    "text": "培训与付款记录。",
                    "content": {"signals": ["violation"]},
                }
            ],
            grounds="再次提交同一批证据，试图重复收费或奖励。",
            request_key="pursuit-challenge-third",
        )
        assert repeated["status"] == CHALLENGE_NO_REVIEW
        assert repeated["final"] is True
        assert repeated["deposit_paid"] is False
        assert float(repeated["deposit_amount"]) == 0.0
        assert env.cash(room, B) == 869_000.0
        assert env.count(room, "ledger_entries") == ledger_after_settle
        assert env.count(room, "attestation_adapter_calls", "case_id = ?", (case_id,)) == 7

        blocked = env.request(
            "POST",
            f"/information/attestation/cases/{case_id}/challenges",
            room=room,
            actor=B,
            expect=409,
            json={
                "grounds": "对更正后的声明再次提出挑战。",
                "claim_id": new_claim_id,
                "request_key": "pursuit-challenge-fourth",
            },
        )
        assert blocked.status_code == 409
        assert env.cash(room, B) == 869_000.0
        assert env.count(room, "attestation_challenges", "case_id = ?", (case_id,)) == 2
        rec.step(
            actor=B,
            action="D201 重复投递：同键重放、对已更正 p1 以新键重提（NO_REVIEW 不扣款）、对生效更正再挑战（409）",
            via="POST /information/attestation/cases/{id}/challenges",
            channel="player",
            result="challenge 行数 1→2（NO_REVIEW 无押金）；ledger/adapter/余额不变；新挑战 409",
        )

        # Restart again after settlement: no double review/payment/claim.
        env.restart_server()
        env.assert_production_schedulers_running(room)
        env.wait_for_next_attestation_tick(room, timeout=25)
        env.observe_quiet(room, seconds=2.4)
        assert env.count(room, "attestation_adapter_calls", "case_id = ?", (case_id,)) == 7
        assert len(list_claims(env, room, JIA, case_id)) == 7
        assert len([e for e in env.rule_events(room, bound["breach_follow"]) if e["payload"].get("executed") is True]) == 1
        assert len([e for e in env.rule_events(room, bound["reward_follow"]) if e["payload"].get("executed") is True]) == 1
        assert env.cash(room, JIA) == 5_810_000.0
        assert env.cash(room, YI) == 1_951_000.0
        assert env.cash(room, B) == 869_000.0
        rec.step(
            actor="system",
            action="结算后再重启并静默观察 ≥2 个调度周期",
            via="env.restart_server(); observe_quiet",
            channel="system",
            result="adapter_calls/claims/rule 事件/余额均不变（无重复复核或付款）",
        )

        # Credit history neutrality and observer scopes (current view; historical
        # as_of semantics remain covered by the existing unit/scenario suite).
        history_before = get_credit(env, room, YI, YI)
        assert history_before["summary"]["attestation"]["statements_by_conclusion"] == {
            "NOT_FOUND": 6,
            "FOUND": 1,
        }
        assert history_before["summary"]["attestation"]["challenges_by_ruling"] == {
            "OVERTURNED": 1,
            "NO_REVIEW": 1,
        }
        assert history_before["summary"]["attestation"]["judgment_overturned_by_review"] == 1
        assert history_before["summary"]["attestation"]["voluntary_corrections"] == 0
        history_blob = json.dumps(history_before, ensure_ascii=False)
        for forbidden in ("FRAUDSTER", "DISHONEST", "INTENTIONAL_DECEPTION", "欺诈", "恶意", "动机"):
            assert forbidden not in history_blob
        public_history = get_credit(env, room, OUTSIDER, YI)
        assert public_history["coverage"]["visible_record_count"] == 0
        public_blob = json.dumps(public_history, ensure_ascii=False)
        for marker in (case_id, p1, new_claim_id, "内部工作假设", "培训报名表"):
            assert marker not in public_blob
        # Credit for the default issuer as a service subject: the self/authorised
        # observer sees the real case; a public observer sees no case id.
        service_credit = get_credit(env, room, JIA, C)
        assert service_credit["guarantees"]["total_exposure"]["status"] == "unknown"
        public_service_credit = get_credit(env, room, OUTSIDER, C)
        assert public_service_credit["guarantees"]["total_exposure"]["status"] == "unknown"
        explicit = get_guarantees(env, room, JIA, C, case_ids=[case_id])
        registered = explicit.json()["guarantees"]["layers"]["registered"]
        assert registered["status"] == "included"
        assert any(item["case_id"] == case_id for item in registered["items"])
        denied = get_guarantees(env, room, OUTSIDER, C, case_ids=[case_id], expect=404)
        assert denied.status_code == 404
        public_guarantees = get_guarantees(env, room, OUTSIDER, C)
        assert public_guarantees.json()["guarantees"]["layers"]["registered"]["items"] == []
        assert "case_id" not in json.dumps(
            public_guarantees.json()["guarantees"], ensure_ascii=False
        )
        rec.step(
            actor="observe",
            action="核对信用/担保：self 可见 6×NOT_FOUND+1×FOUND、1 OVERTURNED+1 NO_REVIEW；public 0 记录；unknown exposure 不显示为 0",
            via="GET /information/credit/{subject}; /information/credit/{service}/guarantees",
            channel="observe",
            result="self/client/public 与显式 case_ids 权限均符合预期；无动机/欺诈标签",
        )

        # D361: case closes after the agreed responsibility end; new challenge refused.
        env.set_clock(room, D361)
        env.wait_for_case_status(room, case_id, "CLOSED", timeout=30)
        closed = get_case(env, room, JIA, case_id)
        assert closed["status"] == "CLOSED"
        assert closed["guarantee_reserved"] == 0.0
        assert closed["closed_at"] == D361
        assert env.cash(room, JIA) == 5_810_000.0
        assert env.cash(room, YI) == 1_951_000.0
        assert env.cash(room, B) == 869_000.0
        after_close = env.request(
            "POST",
            f"/information/attestation/cases/{case_id}/challenges",
            room=room,
            actor=B,
            expect=409,
            json={
                "grounds": "after close",
                "claim_id": p1,
                "request_key": "pursuit-after-close",
                "materials": [
                    {"title": "关案后材料", "text": "不能受理", "content": {"signals": ["violation"]}}
                ],
            },
        )
        assert after_close.status_code == 409
        rec.step(
            actor="system",
            action="D361 责任期结束：案件关闭；关案后再挑战被拒绝（409）",
            via="生产认证 tick + POST /information/attestation/cases/{id}/challenges",
            channel="service",
            result="status=CLOSED, closed_at=D361, guarantee_reserved=0；余额保持终值",
        )

        assert env.write_retries == []
        env.assert_real_data_untouched()
        rec.extra(
            "旧场景参数（允许迟到追索分支）",
            {
                "JIA_initial": BASE_CASH[JIA],
                "YI_initial": BASE_CASH[YI],
                "B_initial": BASE_CASH[B],
                "retainer": RETAINER_FEE,
                "case_fee": CERT_FEE,
                "guarantee_limit": GUARANTEE_LIMIT,
                "bond_funded": BOND_CASH,
                "training_fee": TRAINING_FEE,
                "chat_intro_fee": CHAT_INTRO_FEE,
                "challenge_deposit": CHALLENGE_DEPOSIT,
                "overturn_payout": OVERTURN_PAYOUT,
                "overturn_client_share": OVERTURN_CLIENT_SHARE,
                "overturn_service_fee": OVERTURN_SERVICE_FEE,
                "breach_amount": BREACH_AMOUNT,
                "reward_amount": REWARD_AMOUNT,
                "final_cash": {
                    JIA: env.cash(room, JIA),
                    YI: env.cash(room, YI),
                    B: env.cash(room, B),
                    C_BOND: env.cash(room, C_BOND),
                    C_OPERATING: env.cash(room, C_OPERATING),
                    D_OPERATING: env.cash(room, D_OPERATING),
                },
                "fixed_contract": bound["breach_fixed"],
                "follow_contract": bound["breach_follow"],
                "reward_contract": bound["reward_follow"],
                "case_id": case_id,
                "p1": p1,
                "corrected_claim": new_claim_id,
            },
        )
        docs = rec.save()
        assert Path(docs["markdown"]).exists() and Path(docs["json"]).exists()
    finally:
        rec.extra(
            "正式入口说明",
            "委托/材料/证据/挑战/信用/余额均经 HTTP；复核、更正、结算、合约付款、关案全部由生产调度驱动。"
            "受控时钟仅用于设置经济时刻，不直接调用任何认证/合约服务。",
        )
