"""Evidence-pack, disclosure and information-market helpers for 《第七份担保》.

Split out of ``seventh_guarantee_fixture`` (kept under the 1200-line limit).
This module imports the shared constants and contract helpers from that fixture;
the main fixture imports these functions lazily inside its builder, so there is
no module-level import cycle.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence
from uuid import uuid4

from seventh_guarantee_fixture import (
    BANK,
    BORROWER_D,
    CREDITOR,
    ENTERPRISE,
    GUARANTOR_PRICE,
    INFORMANT,
    INFORMANT2,
    INVESTIGATOR,
    INVESTOR,
    INVESTOR_PRICE,
    OPERATOR_ID,
    PRIOR_KEYS,
    REPORTER,
    T_B56_CHALLENGE,
    T_B7_DEFAULT,
    T_B_PUBLIC,
    T_DEADLINE_TICK,
    T_EVIDENCE,
    T_GUARANTOR_PAY,
    T_INVESTOR_PAY,
    T_PUBLIC_DISCLOSE,
    T_REPAY_DUE,
    T_SUBMIT,
    find_item,
    settle_simple_contract,
)

def _run_repayments(
    env: Any, contracts: ContractService, prior: dict[str, dict[str, Any]], b7: dict[str, Any], *, mixed: bool
) -> None:
    env.set_time(T_REPAY_DUE)
    for key in PRIOR_KEYS:
        spec = prior[key]
        contracts.run_rules(contract_id=spec["contract_id"], actor_id=CREDITOR)
    if not mixed:
        # Normal variant: the seventh loan is repaid at its own due time 10:37.
        env.set_time(T_B7_DEFAULT)
        contracts.run_rules(contract_id=b7["loan_contract_id"], actor_id=BANK)


def _build_evidence_library(
    env: Any,
    *,
    svc: AttestationService,
    news: NewsService,
    chat: ChatService,
    evidence: NewsEvidenceService,
    retainer_event_id: str,
) -> dict[str, Any]:
    """Private intel, same-source retelling, false declaration, drafts, packs."""
    env.set_time(T_EVIDENCE)
    out: dict[str, Any] = {}

    # --- private intel 1: original + same-source retelling (one source group) ---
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

    # --- independent source: a different card, different source group -------------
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

    # --- B-authored cards (B holds ownership -> can explicitly disclose) ----------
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
            card_id=card_id, author_id=INVESTIGATOR, text=text, now=T_EVIDENCE
        )
        news.grant_ownership(
            card_id=card_id, to_user_id=INVESTIGATOR, granter_id=INVESTIGATOR, now=T_EVIDENCE
        )
        return card_id, variant_id

    card_enterprise, v_enterprise = authored_card(
        text="第七笔借款企业将贷款资金转付关联供应商，到期还款账户无款。",
        tag="enterprise",
    )
    card_brief, v_owned = authored_card(
        text="调查简报：部分担保项目出现还款异常；公开的无违约记录仅覆盖已披露范围，不足以代表全部担保风险。",
        tag="public-brief",
    )
    card_unrelated, v_unrelated = authored_card(
        text="无关案件简报：另一宗泊位租赁争议的内部记录（与本次披露无关）。",
        tag="unrelated",
    )

    # --- reviewer-only source: informant identity message in a real PM thread ------
    pm, _ = chat.open_pm(requester_id=INVESTIGATOR, target_id=INFORMANT)
    msg = chat.send_pm_message(
        thread_id=pm.thread_id,
        sender_id=INFORMANT,
        message_type="TEXT",
        content="内部确认：相关资金已转出，借款方到期无法还款。",
    )
    msg_id = str(msg.payload["message_id"])

    # --- the borrower's false statement is a real chat record ("was stated"),
    # not a declaration B could record for someone else (declarations are
    # declarant-only); B is a PM participant, so B may reference this version. ---
    pm_false, _ = chat.open_pm(requester_id=INVESTIGATOR, target_id=BORROWER_D)
    false_msg = chat.send_pm_message(
        thread_id=pm_false.thread_id,
        sender_id=BORROWER_D,
        message_type="TEXT",
        content="本公司已按期足额偿还全部担保贷款，不存在任何违约。",
    )
    false_msg_id = str(false_msg.payload["message_id"])

    # --- declarations are statements, never facts ----------------------------------
    def declare(actor: str, text: str, *, subject: str | None = None) -> str:
        result = evidence.declare(
            actor, text=text, declared_at=T_EVIDENCE, subject_ref=subject
        )
        assert result["ok"] is True, result
        assert result["declaration"]["assertion_only"] is True
        return str(result["declaration"]["declaration_id"])

    d_b_prior = declare(
        INVESTIGATOR,
        "调查判断：部分担保项目借款方未按期还款，且公开记录只覆盖已披露项目。",
    )
    d_b_draft = declare(
        INVESTIGATOR,
        "内部工作假设：借款方将贷款资金转付关联供应商，待核实。",
    )
    d_b_public = declare(
        INVESTIGATOR,
        "调查者公开说明：根据现有材料，部分担保项目出现还款异常，公开的无违约记录不足以代表全部担保风险。",
    )

    # --- packs: prior-case evidence, seventh-case evidence, public brief ----------
    pack_prior = evidence.build_pack(
        INVESTIGATOR,
        items=[
            {"variant_id": v_orig, "label": "线报原件：部分担保贷款到期未还"},
            {"variant_id": v_retell, "label": "同源转述（同一线报）"},
            {"variant_id": v_indep, "label": "独立来源：资金转付供应商"},
            {"event_id": retainer_event_id, "label": "调查服务合同结算凭证"},
            {"message_id": false_msg_id, "label": "借款方声明（聊天原文，仅曾声明）"},
            {"kind": "declaration", "declaration_id": d_b_prior, "label": "调查者判断（声明材料）"},
            {"kind": "declaration", "declaration_id": d_b_draft, "label": "调查者工作底稿", "draft": True},
            {"message_id": msg_id, "label": "线人身份底稿", "sharing": "REVIEWER_ONLY"},
        ],
        purpose="DISPUTE",
        title="前六笔担保调查证据包",
        summary="同一线报+转述、独立来源、真实合同凭证、虚假声明、底稿与线人身份底稿",
        now=T_EVIDENCE,
    )
    assert pack_prior["ok"] is True, pack_prior
    pack_seventh = evidence.build_pack(
        INVESTIGATOR,
        items=[
            {"variant_id": v_enterprise, "label": "第七笔借款企业资金流向"},
            {"event_id": retainer_event_id, "label": "调查服务合同结算凭证"},
            {"message_id": false_msg_id, "label": "借款方声明（聊天原文，仅曾声明）"},
        ],
        purpose="DISPUTE",
        title="第七笔担保调查证据包",
        summary="第七笔借款资金转付与借款方虚假声明",
        now=T_EVIDENCE,
    )
    assert pack_seventh["ok"] is True, pack_seventh
    pack_public = evidence.build_pack(
        INVESTIGATOR,
        items=[
            {"variant_id": v_owned, "label": "公开简报（可公开）"},
            {"kind": "declaration", "declaration_id": d_b_public, "label": "调查者公开说明（声明材料）"},
            {"variant_id": v_unrelated, "label": "无关案件简报（不公开）"},
            {"variant_id": v_orig, "label": "线报原件（非公开）"},
            {"kind": "declaration", "declaration_id": d_b_draft, "label": "调查者工作底稿", "draft": True},
        ],
        purpose="GENERAL",
        title="公开简报与未公开材料",
        summary="只公开简报与公开说明；无关简报、线报原件与工作底稿保持不公开",
        now=T_EVIDENCE,
    )
    assert pack_public["ok"] is True, pack_public

    out.update(
        {
            "card_intel": card_intel,
            "v_orig": v_orig,
            "v_retell": v_retell,
            "card_indep": card_indep,
            "v_indep": v_indep,
            "card_enterprise": card_enterprise,
            "v_enterprise": v_enterprise,
            "card_brief": card_brief,
            "v_owned": v_owned,
            "card_unrelated": card_unrelated,
            "v_unrelated": v_unrelated,
            "msg_id": msg_id,
            "false_msg_id": false_msg_id,
            "retainer_event_id": retainer_event_id,
            "declarations": {
                "b_prior": d_b_prior,
                "b_draft": d_b_draft,
                "b_public": d_b_public,
            },
            "pack_prior": pack_prior,
            "pack_seventh": pack_seventh,
            "pack_public": pack_public,
        }
    )
    return out


# ---------------------------------------------------------------------------
# Default public disclosure / information-market deals (mixed variant)
# ---------------------------------------------------------------------------


def _public_statements_and_refusals(
    env: Any,
    svc: AttestationService,
    *,
    claims: dict[str, str],
    b4_correction_id: str,
) -> dict[str, Any]:
    """Clients disclose three true no-violation passes; guarantor refusal stays denied."""
    env.set_time(T_PUBLIC_DISCLOSE)
    out: dict[str, Any] = {"disclosures": {}}
    for key in ("B1", "B2", "B3"):
        out["disclosures"][key] = svc.disclose_statement(
            claim_id=claims[key], actor_id=CREDITOR, now=T_PUBLIC_DISCLOSE
        )
    out["b1_replay"] = svc.disclose_statement(
        claim_id=claims["B1"], actor_id=CREDITOR, now=T_PUBLIC_DISCLOSE
    )
    # The guarantor's own service policy has public_disclosure_allowed=False and
    # it is not the client: it cannot unilaterally publish the B4 correction.
    from ifrontier.services.attestation_registry import AttestationNotFoundError

    refusal: dict[str, Any] | None = None
    try:
        svc.disclose_statement(
            claim_id=b4_correction_id, actor_id=OPERATOR_ID, now=T_PUBLIC_DISCLOSE
        )
    except AttestationNotFoundError as exc:
        refusal = {"error_type": type(exc).__name__, "message": str(exc)}
    out["guarantor_disclosure_refusal"] = refusal
    return out


def _information_market_deals(
    env: Any,
    *,
    svc: AttestationService,
    contracts: ContractService,
    evidence: NewsEvidenceService,
    news: NewsService,
    library: dict[str, Any],
) -> dict[str, Any]:
    """Investor buys exclusive access; guarantor pays for a confidential report;
    investigator publishes only a sanitised part and broadcasts the brief."""
    out: dict[str, Any] = {}
    pack_prior = library["pack_prior"]
    pack_seventh = library["pack_seventh"]
    pack_public = library["pack_public"]
    false_msg_id = library["false_msg_id"]
    d_b_public = library["declarations"]["b_public"]

    prior_items = {
        "v_orig": find_item(pack_prior, version_id=library["v_orig"])["item_id"],
        "v_retell": find_item(pack_prior, version_id=library["v_retell"])["item_id"],
        "v_indep": find_item(pack_prior, version_id=library["v_indep"])["item_id"],
        "false_msg": find_item(pack_prior, version_id=false_msg_id)["item_id"],
    }
    seventh_items = {
        "v_enterprise": find_item(pack_seventh, version_id=library["v_enterprise"])["item_id"],
        "false_msg": find_item(pack_seventh, version_id=false_msg_id)["item_id"],
    }
    public_items = {
        "v_owned": find_item(pack_public, version_id=library["v_owned"])["item_id"],
        "d_b_public": find_item(pack_public, version_id=d_b_public)["item_id"],
        "v_unrelated": find_item(pack_public, version_id=library["v_unrelated"])["item_id"],
        "v_orig": find_item(pack_public, version_id=library["v_orig"])["item_id"],
        "d_b_draft": find_item(pack_public, version_id=library["declarations"]["b_draft"])["item_id"],
    }

    # --- 1) investor buys exclusive READERS access to the prior-case evidence -----
    env.set_time(T_INVESTOR_PAY)
    investor_cid = settle_simple_contract(
        env,
        contracts,
        payer=INVESTOR,
        payee=INVESTIGATOR,
        amount=INVESTOR_PRICE,
        at=T_INVESTOR_PAY,
        title="独家担保风险证据包阅读权（投资者采购）",
        note="explicit READERS licence for selected items; source ownership stays with the investigator",
    )
    investor_grant = evidence.disclose(
        pack_prior["pack"]["pack_id"],
        actor_id=INVESTIGATOR,
        scope_type="READERS",
        reader_ids=[INVESTOR],
        item_ids=[prior_items["v_orig"], prior_items["v_retell"], prior_items["v_indep"], prior_items["false_msg"]],
        request_key="investor-exclusive-readers",
        now=T_INVESTOR_PAY,
    )
    investor_grant_replay = evidence.disclose(
        pack_prior["pack"]["pack_id"],
        actor_id=INVESTIGATOR,
        scope_type="READERS",
        reader_ids=[INVESTOR],
        item_ids=[prior_items["v_orig"], prior_items["v_retell"], prior_items["v_indep"], prior_items["false_msg"]],
        request_key="investor-exclusive-readers",
        now=T_INVESTOR_PAY,
    )

    # --- 2) guarantor pays for a confidential investigation report ----------------
    env.set_time(T_GUARANTOR_PAY)
    guarantor_cid = settle_simple_contract(
        env,
        contracts,
        payer=OPERATOR_ID,
        payee=INVESTIGATOR,
        amount=GUARANTOR_PRICE,
        at=T_GUARANTOR_PAY,
        title="保密调查服务（第七份担保，担保机构采购）",
        note="confidential report granted only to the guarantor; no automatic public disclosure or automatic penalty in this prototype",
    )
    guarantor_grant = evidence.disclose(
        pack_seventh["pack"]["pack_id"],
        actor_id=INVESTIGATOR,
        scope_type="READERS",
        reader_ids=[OPERATOR_ID],
        item_ids=[seventh_items["v_enterprise"], seventh_items["false_msg"]],
        request_key="guarantor-confidential-readers",
        now=T_GUARANTOR_PAY,
    )

    # --- 3) investigator publishes only part of the material + public news --------
    env.set_time(T_B_PUBLIC)
    denied_public = evidence.disclose(
        pack_public["pack"]["pack_id"],
        actor_id=INVESTIGATOR,
        scope_type="PUBLIC",
        item_ids=[public_items["v_owned"], public_items["v_orig"]],
        request_key="b-public-attempt-with-private-source",
        now=T_B_PUBLIC,
    )
    public_grant = evidence.disclose(
        pack_public["pack"]["pack_id"],
        actor_id=INVESTIGATOR,
        scope_type="PUBLIC",
        item_ids=[public_items["v_owned"], public_items["d_b_public"]],
        request_key="b-public-brief",
        now=T_B_PUBLIC,
    )
    public_grant_replay = evidence.disclose(
        pack_public["pack"]["pack_id"],
        actor_id=INVESTIGATOR,
        scope_type="PUBLIC",
        item_ids=[public_items["v_owned"], public_items["d_b_public"]],
        request_key="b-public-brief",
        now=T_B_PUBLIC,
    )
    from uuid import uuid4

    broadcast_corr = uuid4()
    delivered, broadcast_event, replayed = news.broadcast_variant_once(
        variant_id=library["v_owned"],
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id=INVESTIGATOR,
        correlation_id=broadcast_corr,
        now=T_B_PUBLIC,
    )
    delivered_replay, broadcast_event_replay, replayed_again = news.broadcast_variant_once(
        variant_id=library["v_owned"],
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id=INVESTIGATOR,
        correlation_id=broadcast_corr,
        now=T_B_PUBLIC,
    )

    out.update(
        {
            "investor_contract_id": investor_cid,
            "investor_grant": investor_grant,
            "investor_grant_replay": investor_grant_replay,
            "guarantor_contract_id": guarantor_cid,
            "guarantor_grant": guarantor_grant,
            "denied_public": denied_public,
            "public_grant": public_grant,
            "public_grant_replay": public_grant_replay,
            "broadcast": {
                "correlation_id": broadcast_corr,
                "delivered": delivered,
                "event": broadcast_event,
                "replayed": replayed,
                "delivered_replay": delivered_replay,
                "replayed_again": replayed_again,
            },
            "prior_items": prior_items,
            "seventh_items": seventh_items,
            "public_items": public_items,
        }
    )
    return out


def _submit_and_challenge(
    env: Any,
    svc: AttestationService,
    evidence: NewsEvidenceService,
    library: dict[str, Any],
    prior: dict[str, dict[str, Any]],
    *,
    b5_late_claim: bool,
) -> dict[str, Any]:
    """Submit packs to B5/B6, file B's challenges, and (optionally) a creditor late filing."""
    pack_prior = library["pack_prior"]
    pack_seventh = library["pack_seventh"]
    prior_items = {
        "v_orig": find_item(pack_prior, version_id=library["v_orig"])["item_id"],
        "v_retell": find_item(pack_prior, version_id=library["v_retell"])["item_id"],
        "v_indep": find_item(pack_prior, version_id=library["v_indep"])["item_id"],
    }
    signals_prior = {
        prior_items["v_orig"]: ["violation"],
        prior_items["v_retell"]: ["violation"],
        prior_items["v_indep"]: ["violation"],
    }
    env.set_time(T_SUBMIT)
    sub_b5 = evidence.submit_pack_to_case(
        pack_prior["pack"]["pack_id"],
        case_id=prior["B5"]["case_id"],
        actor_id=INVESTIGATOR,
        adapter_signals=signals_prior,
        request_key="b5-pack-submit",
        now=T_SUBMIT,
    )
    sub_b5_replay = evidence.submit_pack_to_case(
        pack_prior["pack"]["pack_id"],
        case_id=prior["B5"]["case_id"],
        actor_id=INVESTIGATOR,
        adapter_signals=signals_prior,
        request_key="b5-pack-submit",
        now=T_SUBMIT,
    )
    sub_b6 = evidence.submit_pack_to_case(
        pack_prior["pack"]["pack_id"],
        case_id=prior["B6"]["case_id"],
        actor_id=INVESTIGATOR,
        adapter_signals=signals_prior,
        request_key="b6-pack-submit",
        now=T_SUBMIT,
    )
    spec = evidence.challenge_material_spec(
        pack_prior["pack"]["pack_id"],
        actor_id=INVESTIGATOR,
        grounds="迟到的举报：到期未还款的证据、独立来源与借款方虚假声明。",
        now=T_SUBMIT,
    )
    assert spec["ok"] is True, spec

    env.set_time(T_B56_CHALLENGE)
    ch_b5 = svc.submit_challenge(
        case_id=prior["B5"]["case_id"],
        challenger_id=INVESTIGATOR,
        grounds="到期未还款；同一线报有转述，另有独立资金转付来源。",
        request_key="b5-challenge",
        materials=[spec["material"]],
        now=T_B56_CHALLENGE,
    )
    ch_b5_replay = svc.submit_challenge(
        case_id=prior["B5"]["case_id"],
        challenger_id=INVESTIGATOR,
        grounds="到期未还款；同一线报有转述，另有独立资金转付来源。",
        request_key="b5-challenge",
        materials=[spec["material"]],
        now=T_B56_CHALLENGE,
    )
    ch_b6 = svc.submit_challenge(
        case_id=prior["B6"]["case_id"],
        challenger_id=INVESTIGATOR,
        grounds="到期未还款；同一线报有转述，另有独立资金转付来源。",
        request_key="b6-challenge",
        materials=[spec["material"]],
        now=T_B56_CHALLENGE,
    )
    late_filing: dict[str, Any] | None = None
    if b5_late_claim:
        # Deadline for B5/B6 is 10:29; at 10:30 (before the tick) a party's
        # late filing is recorded LATE without deposit or review.
        late_filing = svc.submit_challenge(
            case_id=prior["B5"]["case_id"],
            challenger_id=CREDITOR,
            grounds="债权人在窗口关闭后才提交的追索",
            request_key="b5-creditor-late",
            materials=[
                {
                    "title": "逾期追索材料",
                    "text": "窗口关闭后才提交",
                    "content": {"signals": ["violation"]},
                }
            ],
            now=T_DEADLINE_TICK,
        )
    return {
        "sub_b5": sub_b5,
        "sub_b5_replay": sub_b5_replay,
        "sub_b6": sub_b6,
        "challenge_spec": spec,
        "ch_b5": ch_b5,
        "ch_b5_replay": ch_b5_replay,
        "ch_b6": ch_b6,
        "late_filing": late_filing,
    }

