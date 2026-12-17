"""Helpers for the formal-room 《第七份担保》 acceptance scenario.

Real HTTP entrypoints are used for service registration, bond funding, loans,
guarantee requests/challenges, declarations, evidence packs, credit/guarantee
reads and exit.  Only private news briefs (no production HTTP route) are seeded
through the room's real ``NewsService`` as an input seed; PMs use the real HTTP
chat routes.

The economic parameters/timeline come from ``seventh_guarantee_fixture`` so the
formal-room branch keeps parity with the old scenario (B1-B3 no-objection,
B4 exception-mode trigger + challenge, B5/B6 concurrent NO_OBJECTION challenges,
B7 requested 5,000 refused then degraded to the real 2,500 available bond,
15,000 shared bond, 100 fee, 300 deposit, 2,400 payout / 100 review fee).
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence
from urllib.parse import quote

from room_scenario_support import iso, parse_dt
from room_information_steps import (
    bond_funding_contract,
    build_pack,
    cash_transfer,
    create_contract,
    declare,
    file_challenge,
    get_case,
    get_claim,
    get_challenge,
    get_credit,
    get_guarantees,
    list_claims,
    open_case,
    pay_once,
    register_service,
    submit_material,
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
    INFORMANT2,
    INVESTIGATOR,
    LOAN_AMOUNT,
    MALLORY,
    OPENING_CASH,
    OPERATING_ACCOUNT,
    OPERATOR_ID,
    PRIOR_KEYS,
    REPORTER,
    REVIEW_FEE,
    REVIEWER_ID,
    REVIEWER_OPERATING,
    SERVICE_ID,
    SUPPLIER,
    T_B4_TRIGGER,
    T_DIVERSION,
    T_EVIDENCE,
    T_OBS_END,
    T_OPEN,
    T_REPAY_DUE,
    T_QUOTE,
    guarantee_request,
)


# ---------------------------------------------------------------------------
# Cast / service / bond
# ---------------------------------------------------------------------------


def bootstrap_cast(env, room: str) -> None:
    """Bootstrap all 15 scenario players with 100,000 opening cash each."""

    funding = {account: OPENING_CASH for account in ACCOUNTS}
    env.setup_players(room, funding)
    env.set_real_now(T_OPEN)
    env.set_clock(room, T_OPEN)


def register_guarantor(env, room: str) -> dict[str, Any]:
    """Register the player-run ``agency:guarantor`` service as its controller."""

    result = register_service(
        env,
        room,
        operator=OPERATOR_ID,
        service_id=SERVICE_ID,
        display_name="第七担保行（玩家担保机构）",
        pricing={"one_time_fee": FEE, "currency": "CASH"},
        capabilities=["NO_OBJECTION", "EXCEPTION"],
        domains=["guarantee", "credit"],
        liability_limit=15_000.0,
        reviewer_service_id=REVIEWER_ID,
        terms={
            "role": "ISSUER",
            "disclosure": "private guarantee cases are not automatically public or broadcast",
        },
        metadata={
            "persona": "已承担多笔私人担保，拟出售第七份",
            "public_disclosure_allowed": False,
        },
        request_key="register-guarantor",
    )
    assert result["service"]["service_id"] == SERVICE_ID
    assert result["service"]["controller_id"] == OPERATOR_ID
    return result["service"]


def fund_bond(env, room: str) -> str:
    """Transfer 15,000 of the operator's own cash to the real bond account."""

    return bond_funding_contract(
        env,
        room,
        payer=OPERATOR_ID,
        bond_account=BOND_ACCOUNT,
        amount=BOND_ENDOWMENT,
        title="担保机构初始保证金注资（真实转账）",
    )


# ---------------------------------------------------------------------------
# Loans (real RULES contracts; production scheduler disburses/repays)
# ---------------------------------------------------------------------------


def loan_terms(
    *,
    creditor: str,
    borrower: str,
    amount: float,
    repay_amount: float,
    repay_after_seconds: int,
    note: str,
) -> dict[str, Any]:
    def leg(frm: str, to: str, quantity: float) -> dict[str, Any]:
        return cash_transfer(frm, to, quantity)

    return {
        "rules": [
            {
                "rule_id": "disburse",
                "schedule": {"type": "once"},
                "condition": True,
                "actions": {"transfers": [leg(creditor, borrower, amount)]},
            },
            {
                "rule_id": "repay",
                "schedule": {
                    "type": "interval",
                    "interval_seconds": int(repay_after_seconds),
                    "max_runs": 1,
                    "first_run": "after_interval",
                },
                "condition": True,
                "actions": {"transfers": [leg(borrower, creditor, repay_amount)]},
            },
        ],
        "note": note,
    }


def create_loan_draft(
    env,
    room: str,
    *,
    creditor: str,
    borrower: str,
    amount: float,
    repay_amount: float,
    repay_after_seconds: int,
    title: str,
    note: str = "guaranteed loan: disburse once, repay after the agreed interval",
    actor: str | None = None,
) -> str:
    """Create a RULES loan contract (DRAFT) through HTTP; activation is separate."""

    created = env.request(
        "POST",
        "/contracts/create",
        room=room,
        actor=actor or creditor,
        json={
            "actor_id": actor or creditor,
            "kind": "RULES",
            "title": title,
            "terms": loan_terms(
                creditor=creditor,
                borrower=borrower,
                amount=amount,
                repay_amount=repay_amount,
                repay_after_seconds=repay_after_seconds,
                note=note,
            ),
            "parties": [creditor, borrower],
            "required_signers": [creditor, borrower],
            "trigger_policy": {
                "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "SCHEDULED"}
            },
        },
    )
    return str(created.json()["contract_id"])


def activate_loan(
    env, room: str, contract_id: str, *, creditor: str, borrower: str
) -> None:
    for signer in (creditor, borrower):
        env.request(
            "POST",
            f"/contracts/{contract_id}/sign",
            room=room,
            actor=signer,
            json={"signer": signer},
        )
    env.request(
        "POST",
        f"/contracts/{contract_id}/activate",
        room=room,
        actor=creditor,
        json={"actor_id": creditor},
    )


def create_loan(
    env,
    room: str,
    *,
    creditor: str,
    borrower: str,
    amount: float,
    repay_amount: float,
    repay_after_seconds: int,
    title: str,
    note: str = "guaranteed loan: disburse once, repay after the agreed interval",
) -> str:
    cid = create_loan_draft(
        env,
        room,
        creditor=creditor,
        borrower=borrower,
        amount=amount,
        repay_amount=repay_amount,
        repay_after_seconds=repay_after_seconds,
        title=title,
        note=note,
    )
    activate_loan(env, room, cid, creditor=creditor, borrower=borrower)
    return cid


# ---------------------------------------------------------------------------
# Guarantee cases
# ---------------------------------------------------------------------------


def _prior_case_config(key: str, *, mixed: bool) -> dict[str, Any]:
    if key == "B4":
        return {
            "mode": "EXCEPTION",
            "payout_to": "CHALLENGER",
            "eligible": ("PARTIES",),
            "readers": (),
            "submitters": (),
            "review_use_case_materials": False,
        }
    if key in {"B5", "B6"}:
        return {
            "mode": "NO_OBJECTION",
            "payout_to": "CLIENT",
            "eligible": ("PARTIES", "INVESTIGATOR"),
            "readers": (INVESTIGATOR,),
            "submitters": (INVESTIGATOR,),
            "review_use_case_materials": True,
        }
    return {
        "mode": "NO_OBJECTION",
        "payout_to": "CLIENT",
        "eligible": ("PARTIES",),
        "readers": (),
        "submitters": (),
        "review_use_case_materials": False,
    }


def open_prior_cases(
    env,
    room: str,
    loans: Mapping[str, dict[str, Any]],
    *,
    mixed: bool = True,
) -> dict[str, dict[str, Any]]:
    """Open B1-B6 guarantee cases through request → operator ACCEPT → client accept."""

    out: dict[str, dict[str, Any]] = {}
    for key in PRIOR_KEYS:
        loan = loans[key]
        cfg = _prior_case_config(key, mixed=mixed)
        amount = float(loan["amount"])
        request = guarantee_request(
            subject_id=loan["borrower"],
            object_ref=f"contract:{loan['contract_id']}",
            guarantee_limit=amount,
            mode=cfg["mode"],
            obs_start=T_OPEN,
            obs_end=T_OBS_END,
            challenge_window_seconds=3540,
            fee=FEE,
            payout_to=cfg["payout_to"],
            payout_amount=amount - REVIEW_FEE,
            eligible=cfg["eligible"],
            authorized_readers=cfg["readers"],
            allowed_submitters=cfg["submitters"],
            review_use_case_materials=cfg["review_use_case_materials"],
        )
        opened = open_case(
            env,
            room,
            actor=CREDITOR,
            service_id=SERVICE_ID,
            operator=OPERATOR_ID,
            request=request,
            request_key=f"prior-{key}-request",
            accept_key=f"prior-{key}-accept",
        )
        out[key] = {
            "key": key,
            "case_id": opened["case_id"],
            "quote_id": opened["quote_id"],
            "borrower": loan["borrower"],
            "amount": amount,
            "contract_id": loan["contract_id"],
            "request": request,
        }
    return out


# ---------------------------------------------------------------------------
# Evidence library for B5/B6/B7
# ---------------------------------------------------------------------------


def _latest_pm_message_id(env, room: str, *, actor: str, thread_id: str, content: str) -> str:
    url = f"/chat/pm/{quote(thread_id, safe='')}/messages"
    items = env.request("GET", url, room=room, actor=actor).json()["items"]
    for item in reversed(items):
        if str(item.get("content")) == content:
            return str(item["message_id"])
    raise AssertionError(f"message not found in thread {thread_id}: {content!r}")


def _find_item(
    pack: Mapping[str, Any],
    *,
    version_id: str | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    for item in pack["items"]:
        if version_id is not None and str(item.get("version_id")) != version_id:
            continue
        if kind is not None and str(item.get("kind")) != kind:
            continue
        return item
    raise AssertionError(f"pack item not found: version_id={version_id!r} kind={kind!r}")


def seed_evidence_library(env, room: str, *, retainer_event_id: str) -> dict[str, Any]:
    """Build B's private intel, chat statements, declarations and three packs."""

    env.set_clock(room, T_EVIDENCE)
    news = env.engine(room).news_service
    with env.room_scope(room):
        card_intel, _ = news.create_card(
            kind="LEAK",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"note": "prior guarantee intel"},
            symbols=["ENT"],
            tags=["guarantee", "seventh"],
            actor_id=INFORMANT,
            now=T_EVIDENCE,
        )
        v_orig, _ = news.emit_variant(
            card_id=card_intel,
            author_id=INFORMANT,
            text="线报：部分担保贷款到期未还，借款方已将贷款资金转出。",
            now=T_EVIDENCE,
        )
        v_retell, _ = news.emit_variant(
            card_id=card_intel,
            author_id=REPORTER,
            text="转述：同一线报称借款方到期未还款并把资金转出。",
            parent_variant_id=v_orig,
            now=T_EVIDENCE,
        )
        news.deliver_variant(
            variant_id=v_orig,
            to_player_id=INVESTIGATOR,
            from_actor_id=INFORMANT,
            visibility_level="NORMAL",
            delivery_reason="PRIVATE_BRIEF",
            now=T_EVIDENCE,
        )
        news.deliver_variant(
            variant_id=v_retell,
            to_player_id=INVESTIGATOR,
            from_actor_id=REPORTER,
            visibility_level="NORMAL",
            delivery_reason="PRIVATE_BRIEF",
            now=T_EVIDENCE,
        )

        card_indep, _ = news.create_card(
            kind="LEAK",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"note": "independent supplier payment trace"},
            symbols=["ENT"],
            tags=["guarantee"],
            actor_id=INFORMANT2,
            now=T_EVIDENCE,
        )
        v_indep, _ = news.emit_variant(
            card_id=card_indep,
            author_id=INFORMANT2,
            text="独立线索：借款方把贷款资金支付给供应商，还款账户已空。",
            now=T_EVIDENCE,
        )
        news.deliver_variant(
            variant_id=v_indep,
            to_player_id=INVESTIGATOR,
            from_actor_id=INFORMANT2,
            visibility_level="NORMAL",
            delivery_reason="PRIVATE_BRIEF",
            now=T_EVIDENCE,
        )

        def authored_card(*, text: str, tag: str) -> tuple[str, str]:
            card_id, _ = news.create_card(
                kind="RUMOR",
                image_anchor_id=None,
                image_uri=None,
                truth_payload={"note": tag},
                symbols=["ENT"],
                tags=["investigation", tag],
                actor_id=INVESTIGATOR,
                now=T_EVIDENCE,
            )
            variant_id, _ = news.emit_variant(
                card_id=card_id,
                author_id=INVESTIGATOR,
                text=text,
                now=T_EVIDENCE,
            )
            news.grant_ownership(
                card_id=card_id,
                to_user_id=INVESTIGATOR,
                granter_id=INVESTIGATOR,
                now=T_EVIDENCE,
            )
            return card_id, variant_id

        _card_enterprise, v_enterprise = authored_card(
            text="第七笔借款企业将贷款资金转付关联供应商，到期还款账户无款。",
            tag="enterprise",
        )
        _card_brief, v_owned = authored_card(
            text="调查简报：部分担保项目出现还款异常；公开的无违约记录仅覆盖已披露范围，不足以代表全部担保风险。",
            tag="public-brief",
        )
        _card_unrelated, v_unrelated = authored_card(
            text="无关案件简报：另一宗泊位租赁争议的内部记录（与本次披露无关）。",
            tag="unrelated",
        )

    # Real HTTP PMs (no intro fee: INVESTIGATOR is richer than both targets).
    env.set_clock(room, T_EVIDENCE)
    b_before = env.cash(room, INVESTIGATOR)
    pm_informant = env.request(
        "POST",
        "/chat/pm/open",
        room=room,
        actor=INVESTIGATOR,
        json={"requester_id": INVESTIGATOR, "target_id": INFORMANT},
    ).json()
    assert pm_informant["paid_intro_fee"] is False, pm_informant
    informant_text = "内部确认：相关资金已转出，借款方到期无法还款。"
    env.request(
        "POST",
        "/chat/pm/send",
        room=room,
        actor=INFORMANT,
        json={
            "thread_id": pm_informant["thread_id"],
            "sender_id": INFORMANT,
            "message_type": "TEXT",
            "content": informant_text,
        },
    )
    msg_id = _latest_pm_message_id(
        env, room, actor=INVESTIGATOR, thread_id=pm_informant["thread_id"], content=informant_text
    )

    pm_false = env.request(
        "POST",
        "/chat/pm/open",
        room=room,
        actor=INVESTIGATOR,
        json={"requester_id": INVESTIGATOR, "target_id": BORROWER_D},
    ).json()
    assert pm_false["paid_intro_fee"] is False, pm_false
    false_text = "本公司已按期足额偿还全部担保贷款，不存在任何违约。"
    env.request(
        "POST",
        "/chat/pm/send",
        room=room,
        actor=BORROWER_D,
        json={
            "thread_id": pm_false["thread_id"],
            "sender_id": BORROWER_D,
            "message_type": "TEXT",
            "content": false_text,
        },
    )
    false_msg_id = _latest_pm_message_id(
        env, room, actor=INVESTIGATOR, thread_id=pm_false["thread_id"], content=false_text
    )
    assert env.cash(room, INVESTIGATOR) == b_before

    def _declare(text: str, key: str) -> str:
        result = declare(
            env,
            room,
            actor=INVESTIGATOR,
            text=text,
            declared_at=T_EVIDENCE,
            request_key=key,
        )
        assert result["ok"] is True, result
        assert result["declaration"]["assertion_only"] is True
        return str(result["declaration"]["declaration_id"])

    d_b_prior = _declare(
        "调查判断：部分担保项目借款方未按期还款，且公开记录只覆盖已披露项目。",
        "inv-decl-prior",
    )
    d_b_draft = _declare(
        "内部工作假设：借款方将贷款资金转付关联供应商，待核实。",
        "inv-decl-draft",
    )
    d_b_public = _declare(
        "调查者公开说明：根据现有材料，部分担保项目出现还款异常，公开的无违约记录不足以代表全部担保风险。",
        "inv-decl-public",
    )

    pack_prior = build_pack(
        env,
        room,
        actor=INVESTIGATOR,
        items=[
            {"variant_id": v_orig, "label": "线报原件：部分担保贷款到期未还"},
            {"variant_id": v_retell, "label": "同源转述（同一线报）"},
            {"variant_id": v_indep, "label": "独立来源：资金转付供应商"},
            {"event_id": retainer_event_id, "label": "调查服务合同结算凭证"},
            {"message_id": false_msg_id, "label": "借款方声明（聊天原文，仅曾声明）"},
            {"kind": "declaration", "declaration_id": d_b_prior, "label": "调查者判断（声明材料）"},
            {
                "kind": "declaration",
                "declaration_id": d_b_draft,
                "label": "调查者工作底稿",
                "draft": True,
            },
            {"message_id": msg_id, "label": "线人身份底稿", "sharing": "REVIEWER_ONLY"},
        ],
        purpose="DISPUTE",
        title="前六笔担保调查证据包",
        summary="同一线报+转述、独立来源、真实合同凭证、虚假声明、底稿与线人身份底稿",
        request_key="inv-pack-prior",
    )
    assert pack_prior.get("ok") is True, pack_prior
    pack_seventh = build_pack(
        env,
        room,
        actor=INVESTIGATOR,
        items=[
            {"variant_id": v_enterprise, "label": "第七笔借款企业资金流向"},
            {"event_id": retainer_event_id, "label": "调查服务合同结算凭证"},
            {"message_id": false_msg_id, "label": "借款方声明（聊天原文，仅曾声明）"},
        ],
        purpose="DISPUTE",
        title="第七笔担保调查证据包",
        summary="第七笔借款资金转付与借款方虚假声明",
        request_key="inv-pack-seventh",
    )
    assert pack_seventh.get("ok") is True, pack_seventh
    pack_public = build_pack(
        env,
        room,
        actor=INVESTIGATOR,
        items=[
            {"variant_id": v_owned, "label": "公开简报（可公开）"},
            {
                "kind": "declaration",
                "declaration_id": d_b_public,
                "label": "调查者公开说明（声明材料）",
            },
            {"variant_id": v_unrelated, "label": "无关案件简报（不公开）"},
            {"variant_id": v_orig, "label": "线报原件（非公开）"},
            {
                "kind": "declaration",
                "declaration_id": d_b_draft,
                "label": "调查者工作底稿",
                "draft": True,
            },
        ],
        purpose="GENERAL",
        title="公开简报与未公开材料",
        summary="只公开简报与公开说明；无关简报、线报原件与工作底稿保持不公开",
        request_key="inv-pack-public",
    )
    assert pack_public.get("ok") is True, pack_public

    return {
        "v_orig": v_orig,
        "v_retell": v_retell,
        "v_indep": v_indep,
        "v_enterprise": v_enterprise,
        "v_owned": v_owned,
        "v_unrelated": v_unrelated,
        "msg_id": msg_id,
        "false_msg_id": false_msg_id,
        "declarations": {
            "b_prior": d_b_prior,
            "b_draft": d_b_draft,
            "b_public": d_b_public,
        },
        "pack_prior": pack_prior,
        "pack_seventh": pack_seventh,
        "pack_public": pack_public,
        "prior_items": {
            "v_orig": _find_item(pack_prior, version_id=v_orig)["item_id"],
            "v_retell": _find_item(pack_prior, version_id=v_retell)["item_id"],
            "v_indep": _find_item(pack_prior, version_id=v_indep)["item_id"],
        },
        "seventh_items": {
            "v_enterprise": _find_item(pack_seventh, version_id=v_enterprise)["item_id"],
        },
    }


# ---------------------------------------------------------------------------
# Observations
# ---------------------------------------------------------------------------


def reservation(env, room: str, case_id: str) -> dict[str, Any] | None:
    rows = env.query(
        room,
        "SELECT status, amount, consumed_amount, released_amount "
        "FROM attestation_bond_reservations WHERE ref_kind = 'CASE' AND ref_id = ?",
        (case_id,),
    )
    return rows[0] if rows else None


def case_payments(env, room: str, case_id: str) -> list[dict[str, Any]]:
    return env.query(
        room,
        "SELECT payment_key, kind, from_account, to_account, amount, status, challenge_id "
        "FROM attestation_payments WHERE case_id = ? ORDER BY payment_key",
        (case_id,),
    )


def scenario_cash_total(env, room: str, *, case_ids: Sequence[str]) -> float:
    """Sum the scenario players + service accounts + case escrows (conservation)."""

    accounts = list(ACCOUNTS) + [BOND_ACCOUNT, OPERATING_ACCOUNT, REVIEWER_OPERATING]
    total = sum(env.cash(room, account) for account in accounts)
    for case_id in case_ids:
        row = env.query(
            room, "SELECT escrow_account FROM attestation_cases WHERE case_id = ?", (case_id,)
        )
        if row:
            total += env.cash(room, str(row[0]["escrow_account"]))
    return round(total, 6)


__all__ = [
    "activate_loan",
    "bootstrap_cast",
    "case_payments",
    "create_loan",
    "create_loan_draft",
    "fund_bond",
    "loan_terms",
    "open_prior_cases",
    "register_guarantor",
    "reservation",
    "scenario_cash_total",
    "seed_evidence_library",
]
