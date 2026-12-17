"""Helper functions for the formal-room late-report acceptance scenarios.

Extracted from ``test_room_late_report.py`` so each test module stays within the
reviewable size target.  All economic/attestation/evidence actions here use the
real HTTP entrypoints via ``room_information_steps``; the only non-HTTP part is
the clearly labelled private-news input seed inside ``_seed_news_and_chat``.
"""
from __future__ import annotations

import json
from typing import Any, Mapping, Sequence
from urllib.parse import quote

from room_scenario_support import EPOCH, day, iso, parse_dt
from room_information_steps import (
    build_pack,
    cash_transfer,
    create_contract,
    declare,
    get_binding,
    get_pack,
    reference_evidence,
)
from late_report_fixture import (
    B,
    BASE_CASH,
    CHAT_INTRO_FEE,
    D0,
    INFORMANT,
    INFORMANT2,
    INFORMANT3,
    JIA,
    OUTSIDER,
    REPORTER,
    TARGET_OBS_END,
    TARGET_OBS_START,
    TARGET_PERIOD,
    YI,
    binding_for_period,
)
from ifrontier.services import attestation_contract_refs as att_refs
from ifrontier.services import attestation_reference as reference
from ifrontier.services.attestation_registry import CONCLUSION_FOUND

SPONSOR = "user:sponsor"
REFUSAL_BOND = 20_000.0
REFUSAL_FEE = 10_000.0


# ---------------------------------------------------------------------------
# Shared setup / evidence helpers
# ---------------------------------------------------------------------------


def _bootstrap_cast(env, room: str, *, sponsor_cash: float) -> None:
    funding = dict(BASE_CASH)
    if sponsor_cash:
        funding[SPONSOR] = float(sponsor_cash)
    env.setup_players(room, funding)
    env.set_real_now(D0)
    env.set_clock(room, D0)


def _latest_pm_message_id(env, room: str, *, actor: str, thread_id: str, content: str) -> str:
    url = f"/chat/pm/{quote(thread_id, safe='')}/messages"
    items = env.request("GET", url, room=room, actor=actor).json()["items"]
    for item in reversed(items):
        if str(item.get("content")) == content:
            return str(item["message_id"])
    raise AssertionError(f"message not found in thread {thread_id}: {content!r}")


def _find_pack_item(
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


def _seed_news_and_chat(
    env,
    room: str,
    *,
    at_clue: str,
    subject_statement: str,
    informant_statement: str,
) -> dict[str, Any]:
    """Input-seed B's private intel / public announcement / chat records.

    News cards/variants/private briefs and the public broadcast are seeded through
    the room's real ``NewsService`` record paths (there is no production HTTP route
    for a private brief or a system-authored announcement).  The chat PMs go
    through the real HTTP routes, including the real intro-fee ledger movement.
    """

    engine = env.engine(room)
    news = engine.news_service
    with env.room_scope(room):
        card1, _ = news.create_card(
            kind="LEAK",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"note": "private intel / statement only"},
            symbols=["YI"],
            tags=["late-report"],
            actor_id=INFORMANT,
            now=at_clue,
        )
        v1, _ = news.emit_variant(
            card_id=card1,
            author_id=INFORMANT,
            text="培训报名表：乙公司三名员工报名“竞争情报与技术支持”课程，讲师来自咨询公司。",
            parent_variant_id=None,
            now=at_clue,
        )
        v2, _ = news.emit_variant(
            card_id=card1,
            author_id=REPORTER,
            text="转述：乙公司三名员工参加技术支持课程，讲师来自咨询公司。",
            parent_variant_id=v1,
            now=at_clue,
        )
        card2, _ = news.create_card(
            kind="LEAK",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"note": "private intel / statement only"},
            symbols=["YI"],
            tags=["late-report"],
            actor_id=INFORMANT2,
            now=at_clue,
        )
        v3, _ = news.emit_variant(
            card_id=card2,
            author_id=INFORMANT2,
            text="付款回单线索：咨询公司向培训讲师支付 50,000，备注“技术支持培训”。",
            parent_variant_id=None,
            now=at_clue,
        )
        card_own, _ = news.create_card(
            kind="LEAK",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"note": "purchased intel"},
            symbols=["YI"],
            tags=["late-report"],
            actor_id=INFORMANT3,
            now=at_clue,
        )
        v_own, _ = news.emit_variant(
            card_id=card_own,
            author_id=INFORMANT3,
            text="匿名线人提供：培训项目内部排班表与课程签到。",
            parent_variant_id=None,
            now=at_clue,
        )
        for variant_id, source, reason in (
            (v1, INFORMANT, "PRIVATE_BRIEF"),
            (v2, REPORTER, "PRIVATE_BRIEF"),
            (v3, INFORMANT2, "PRIVATE_BRIEF"),
            (v_own, INFORMANT3, "PURCHASED"),
        ):
            news.deliver_variant(
                variant_id=variant_id,
                to_player_id=B,
                from_actor_id=source,
                visibility_level="NORMAL",
                delivery_reason=reason,
                now=at_clue,
            )
        news.grant_ownership(
            card_id=card_own, to_user_id=B, granter_id=INFORMANT3, now=at_clue
        )

        card_pub, _ = news.create_card(
            kind="DISCLOSURE",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"note": "public announcement; not a finding"},
            symbols=["YI"],
            tags=["late-report"],
            actor_id="system",
            now=at_clue,
        )
        v_pub, _ = news.emit_variant(
            card_id=card_pub,
            author_id="system",
            text="正式公告：本季度合规培训采购完成。",
            parent_variant_id=None,
            now=at_clue,
        )
        news.follow(follower_id=B, followee_id="system")
        news.broadcast_variant(
            variant_id=v_pub,
            channel="GLOBAL_MANDATORY",
            visibility_level="NORMAL",
            actor_id="system",
            now=at_clue,
        )

    # Real HTTP PMs (the B→YI intro fee is a real ledger movement; B is the
    # poorer requester, so the 1,000 intro fee is charged as in the old fixture).
    env.set_clock(room, at_clue)
    b_cash_before = env.cash(room, B)
    opened_subject = env.request(
        "POST",
        "/chat/pm/open",
        room=room,
        actor=B,
        json={"requester_id": B, "target_id": YI},
    ).json()
    assert opened_subject["paid_intro_fee"] is True, opened_subject
    assert float(opened_subject["intro_fee_cash"]) == CHAT_INTRO_FEE
    env.request(
        "POST",
        "/chat/pm/send",
        room=room,
        actor=YI,
        json={
            "thread_id": opened_subject["thread_id"],
            "sender_id": YI,
            "message_type": "TEXT",
            "content": subject_statement,
        },
    )
    subject_msg_id = _latest_pm_message_id(
        env, room, actor=B, thread_id=opened_subject["thread_id"], content=subject_statement
    )

    opened_informant = env.request(
        "POST",
        "/chat/pm/open",
        room=room,
        actor=B,
        json={"requester_id": B, "target_id": INFORMANT},
    ).json()
    assert opened_informant["paid_intro_fee"] is False, opened_informant
    env.request(
        "POST",
        "/chat/pm/send",
        room=room,
        actor=INFORMANT,
        json={
            "thread_id": opened_informant["thread_id"],
            "sender_id": INFORMANT,
            "message_type": "TEXT",
            "content": informant_statement,
        },
    )
    informant_msg_id = _latest_pm_message_id(
        env, room, actor=B, thread_id=opened_informant["thread_id"], content=informant_statement
    )
    assert env.cash(room, B) == b_cash_before - CHAT_INTRO_FEE

    return {
        "v1": v1,
        "v2": v2,
        "v3": v3,
        "v_own": v_own,
        "v_pub": v_pub,
        "subject_msg_id": subject_msg_id,
        "informant_msg_id": informant_msg_id,
    }


def _build_evidence_pack(
    env,
    room: str,
    *,
    case_id: str,
    claim_id: str,
    receipt_event_id: str,
    news_ids: Mapping[str, str],
    at_pack: str,
    request_key: str,
) -> dict[str, Any]:
    """Declare, reference, and build B's 11-item evidence pack over HTTP."""

    env.set_clock(room, at_pack)
    decl_b = declare(
        env,
        room,
        actor=B,
        text="我的判断：付款回单与培训报名表对应同一批培训；乙的“普通客户支持”说法不实。",
        declared_at=at_pack,
        subject_ref=YI,
        request_key=f"{request_key}-decl-b",
    )
    draft_b = declare(
        env,
        room,
        actor=B,
        text="内部工作假设：待核实讲师身份与课程内容，暂不对外。",
        declared_at=at_pack,
        request_key=f"{request_key}-draft-b",
    )
    assert decl_b["ok"] is True and draft_b["ok"] is True
    decl_b_id = str(decl_b["declaration"]["declaration_id"])
    draft_b_id = str(draft_b["declaration"]["declaration_id"])

    # Evidence references (read-only): B resolves each lawful source.
    for payload in (
        {"kind": "variant", "variant_id": news_ids["v1"]},
        {"kind": "variant", "variant_id": news_ids["v2"]},
        {"kind": "variant", "variant_id": news_ids["v3"]},
        {"kind": "news_variant", "variant_id": news_ids["v_pub"]},
        {"kind": "receipt", "event_id": receipt_event_id},
        {"kind": "claim", "claim_id": claim_id},
        {"kind": "chat_message", "message_id": news_ids["subject_msg_id"]},
        {"kind": "declaration", "declaration_id": decl_b_id},
    ):
        result = reference_evidence(env, room, actor=B, payload=payload)
        assert result.get("ok") is True, (payload, result)
        assert result["item"]["evidence_key"]

    items = [
        {"variant_id": news_ids["v1"], "label": "培训报名表（原件）"},
        {"variant_id": news_ids["v2"], "label": "同源转述（培训报名表）"},
        {"variant_id": news_ids["v3"], "label": "付款回单线索（独立来源）"},
        {"event_id": receipt_event_id, "label": "培训服务采购合约结算凭证（真实收据）"},
        {"variant_id": news_ids["v_pub"], "label": "正式公告（公开）"},
        {"claim_id": claim_id, "label": "C 的 p1 期报告"},
        {"message_id": news_ids["subject_msg_id"], "label": "乙的私人陈述（声明材料）"},
        {"kind": "declaration", "declaration_id": decl_b_id, "label": "B 的说明（声明材料）"},
        {
            "message_id": news_ids["informant_msg_id"],
            "label": "线人身份底稿",
            "sharing": "REVIEWER_ONLY",
        },
        {
            "kind": "declaration",
            "declaration_id": draft_b_id,
            "label": "B 的工作底稿",
            "draft": True,
        },
        {"variant_id": news_ids["v_own"], "label": "B 购买的排班表情报"},
    ]
    pack = build_pack(
        env,
        room,
        actor=B,
        items=items,
        purpose="CASE",
        case_id=case_id,
        title="迟到的举报：证据包",
        summary="B 收集的培训课程、真实付款凭证、同源转述、私人陈述与底稿",
        request_key=request_key,
    )
    assert pack.get("ok") is True, pack
    assert pack.get("facts_established") == []
    assert len(pack["items"]) == len(items)
    pack_id = str(pack["pack"]["pack_id"])
    item_v1 = _find_pack_item(pack, version_id=news_ids["v1"])["item_id"]
    item_v3 = _find_pack_item(pack, version_id=news_ids["v3"])["item_id"]
    item_receipt = _find_pack_item(pack, version_id=receipt_event_id)["item_id"]
    item_draft = _find_pack_item(pack, kind="declaration", version_id=draft_b_id)["item_id"]

    # Pack read scopes before submission: owner B sees content; non-owner gets 404.
    owner_view = get_pack(env, room, B, pack_id)
    assert owner_view.status_code == 200
    assert owner_view.json()["view"] == "OWNER"
    assert "内部工作假设" in owner_view.text
    assert get_pack(env, room, JIA, pack_id, expect=404).status_code == 404
    assert get_pack(env, room, OUTSIDER, pack_id, expect=404).status_code == 404

    return {
        "pack_id": pack_id,
        "decl_b_id": decl_b_id,
        "draft_b_id": draft_b_id,
        "item_v1": item_v1,
        "item_v3": item_v3,
        "item_receipt": item_receipt,
        "item_draft": item_draft,
        "items": pack["items"],
    }


def _bound_contract(
    env,
    room: str,
    *,
    case_id: str,
    payer: str,
    payee: str,
    amount: float,
    title: str,
    follow: bool,
) -> tuple[str, dict[str, Any]]:
    binding = binding_for_period(
        case_id,
        follow=follow,
        period_index=TARGET_PERIOD,
        obs_start=TARGET_OBS_START,
        obs_end=TARGET_OBS_END,
        accepted_conclusions=(CONCLUSION_FOUND,),
    )
    ref = f"{att_refs.ATTESTATION_VAR_PREFIX}{reference.binding_digest(binding)}"
    terms = {
        "attestation_bindings": [binding],
        "rules": [
            {
                "rule_id": "r1",
                "schedule": {"type": "once"},
                "condition": {"op": "==", "left": {"var": ref}, "right": "ACCEPTED"},
                "actions": {"transfers": [cash_transfer(payer, payee, amount)]},
            }
        ],
        "note": title,
    }
    contract_id = create_contract(
        env,
        room,
        actor=payer,
        kind="RULES",
        title=title,
        terms=terms,
        parties=[payer, payee],
        required_signers=[payer, payee],
        trigger_policy={
            "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "SCHEDULED"}
        },
    )
    return contract_id, binding


def _binding_view(env, room: str, actor: str, contract_id: str) -> dict[str, Any]:
    return get_binding(env, room, actor, contract_id).json()["binding"]


def _payment_rows(env, room: str, case_id: str) -> list[dict[str, Any]]:
    return env.query(
        room,
        "SELECT payment_key, kind, from_account, to_account, amount, status "
        "FROM attestation_payments WHERE case_id = ? ORDER BY payment_key",
        (case_id,),
    )


def _case_escrow_account(env, room: str, case_id: str) -> str:
    row = env.query(
        room, "SELECT escrow_account FROM attestation_cases WHERE case_id = ?", (case_id,)
    )
    assert row, case_id
    return str(row[0]["escrow_account"])


def _reservation(env, room: str, case_id: str) -> dict[str, Any] | None:
    rows = env.query(
        room,
        "SELECT status, amount, consumed_amount, released_amount "
        "FROM attestation_bond_reservations WHERE ref_kind = 'CASE' AND ref_id = ?",
        (case_id,),
    )
    return rows[0] if rows else None
