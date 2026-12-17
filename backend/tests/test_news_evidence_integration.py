"""Integration: evidence packs over real receipts, cases and the late-report flow.

These tests use the isolated real SQLite room, the real ``NewsService``,
``ContractService``, ``ChatService``, the real attestation service with its
offline deterministic adapter, and the existing attestation fixture.  No
network or online model is used.

Covered integration points:
* transaction receipts reference real contract settlement / rule events; a
  contract party who is not the account controller sees the minimal-disclosure
  redaction, while the account controller sees the raw read;
* an evidence pack is submitted through the public ``submit_material`` API with
  per-item visibility and per-audience manifests; reviewer-only material and
  drafts never enter a case reader's view;
* the "迟到的举报" prototype: B collects multiple related materials from B's
  own private intel library (independent sources plus same-source retellings),
  submits them to the case, files a challenge and the independent reviewer
  overturns C's initial report using the submitted evidence; C/B/D read scopes,
  versions and source groups are checked, and B's drafts stay private;
* multiple packs, CASE-scope disclosure, claim disclosure restricted to the
  attestation service, insufficient/denied submissions and idempotency.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from uuid import uuid4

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
    T2_10,
    T3,
    T4,
    base_request,
    env,
    open_case,
)

from ifrontier.infra.sqlite.db import get_connection  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.services.attestation_registry import (  # noqa: E402
    AttestationNotFoundError,
    CHALLENGE_OVERTURNED,
    CONCLUSION_FOUND,
    CONCLUSION_NOT_FOUND,
)
from ifrontier.services.chat import ChatService  # noqa: E402
from ifrontier.services.contracts import ContractService  # noqa: E402
from ifrontier.services.news import NewsService  # noqa: E402
from ifrontier.services.news_evidence import NewsEvidenceService  # noqa: E402


def _news() -> NewsService:
    return NewsService(SqliteEventStore())


def _mk_card(news: NewsService, *, actor: str, text: str, kind: str = "LEAK", at: str = T0):
    card_id, _ = news.create_card(
        kind=kind,
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "test"},
        symbols=["AAA"],
        tags=["test"],
        actor_id=actor,
        now=at,
    )
    variant_id, _ = news.emit_variant(
        card_id=card_id, author_id=actor, text=text, parent_variant_id=None, now=at
    )
    return card_id, variant_id


def _deliver(news: NewsService, variant_id: str, to_player: str, *, at: str = T0, reason: str = "PRIVATE_BRIEF", frm: str = "user:informant"):
    news.deliver_variant(
        variant_id=variant_id,
        to_player_id=to_player,
        from_actor_id=frm,
        visibility_level="NORMAL",
        delivery_reason=reason,
        now=at,
    )


def _count_if_exists(table: str) -> int:
    row = get_connection().execute(
        "SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if int(row[0]) == 0:
        return 0
    return int(get_connection().execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()[0])


def _texts(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _event_id(contract_id: str, *logical_types: str) -> str:
    aliases: list[str] = []
    for logical in logical_types:
        aliases.extend([logical, "EventType." + logical.replace(".", "_").upper()])
    marks = ",".join("?" for _ in aliases)
    row = get_connection().execute(
        f"SELECT event_id FROM events WHERE contract_id = ? AND event_type IN ({marks}) "
        "ORDER BY occurred_at ASC, rowid ASC LIMIT 1",
        (contract_id, *aliases),
    ).fetchone()
    assert row is not None, f"no event {logical_types} for {contract_id}"
    return str(row["event_id"])


def _find_item(pack: dict, *, version_id: str | None = None, kind: str | None = None) -> dict:
    for item in pack["items"]:
        if version_id is not None and item["version_id"] != version_id:
            continue
        if kind is not None and item["kind"] != kind:
            continue
        return item
    raise AssertionError(f"item not found: version_id={version_id!r} kind={kind!r}")


# ---------------------------------------------------------------------------
# 1. Real receipts: contract settlement + rule event minimal disclosure
# ---------------------------------------------------------------------------


def test_receipt_references_real_contract_events_and_redacts_private_reads(env):
    env.new_room()
    env.set_time(T1)
    news = _news()
    contracts = ContractService(SqliteEventStore())
    svc = NewsEvidenceService(event_store=SqliteEventStore())

    # 1a. Manual settlement: B is the payee and a contract party, so B holds a real receipt.
    cid = contracts.create_contract(
        kind="SERVICE",
        title="技术培训服务采购",
        terms={
            "transfers": [
                {"from": "user:subject", "to": "user:b", "asset_type": "CASH", "symbol": "CASH", "quantity": 50000}
            ],
            "note": "training service fee",
        },
        parties=["user:subject", "user:b"],
        required_signers=["user:subject", "user:b"],
        actor_id="user:subject",
    )
    contracts.sign_contract(contract_id=cid, signer="user:subject")
    contracts.sign_contract(contract_id=cid, signer="user:b")
    contracts.activate_contract(contract_id=cid, actor_id="user:subject")
    contracts.settle_contract(contract_id=cid, actor_id="user:subject")
    settled_event = _event_id(cid, "contract.settled")

    ref = svc.reference_receipt("user:b", event_id=settled_event)
    assert ref["ok"] is True and ref["status"] == "OK"
    item = ref["item"]
    assert item["kind"] == "receipt"
    assert "CONTRACT_PARTY" in item["permission_basis"]
    assert "ACCOUNT_CONTROLLER" in item["permission_basis"]  # B is the payee controller
    assert item["permissions"] == {
        "read": True,
        "hold": True,
        "formal_verification": True,
        "contract_reference": True,
        "public_disclosure": True,
        "resale": False,
    }
    snap = item["snapshot"]
    assert snap["event_type"] in {"contract.settled", "EventType.CONTRACT_SETTLED"}
    assert snap["contract_id"] == cid and snap["contract_title"] == "技术培训服务采购"
    assert snap["ref_table"] == "events" and snap["event_id"] == settled_event
    assert item["source_group"] == f"contract:{cid}"
    assert item["obtained_at"] == T1
    assert len(snap["ledger_entries"]) == 2
    assert {e["account_id"] for e in snap["ledger_entries"]} == {"user:subject", "user:b"}
    assert sum(e["delta"] for e in snap["ledger_entries"]) == 0.0  # double-entry receipt
    # The contract party receipt is private material: strangers get the generic denial.
    assert svc.reference_receipt("user:mallory", event_id=settled_event)["status"] == "UNAUTHORIZED"
    assert svc.reference_receipt("public", event_id=settled_event)["status"] == "UNAUTHORIZED"
    missing = str(uuid4())
    assert svc.reference_receipt("user:mallory", event_id=missing)["status"] == "UNAUTHORIZED"

    # 1b. Rule execution: the party who is not the account controller gets the redacted
    # raw read, while the account controller sees it; both identify the same event version.
    cid2 = contracts.create_contract(
        kind="RULES",
        title="技术支持课程费用",
        terms={
            "rules": [
                {
                    "rule_id": "r1",
                    "schedule": {"type": "once"},
                    "condition": {"op": ">=", "left": {"var": "cash:user:subject"}, "right": 1000},
                    "actions": {
                        "transfers": [
                            {"from": "user:subject", "to": "user:b", "asset_type": "CASH", "symbol": "CASH", "quantity": 100}
                        ]
                    },
                }
            ]
        },
        parties=["user:subject", "user:b"],
        required_signers=["user:subject", "user:b"],
        actor_id="user:subject",
    )
    contracts.sign_contract(contract_id=cid2, signer="user:subject")
    contracts.sign_contract(contract_id=cid2, signer="user:b")
    contracts.activate_contract(contract_id=cid2, actor_id="user:subject")
    contracts.run_rules(contract_id=cid2, actor_id="user:subject")
    rule_event = _event_id(cid2, "contract.rule_executed")

    by_b = svc.reference_receipt("user:b", event_id=rule_event)
    by_subject = svc.reference_receipt("user:subject", event_id=rule_event)
    assert by_b["ok"] is True and by_subject["ok"] is True
    assert by_b["item"]["content_digest"] == by_subject["item"]["content_digest"]  # same event version
    assert "CONTRACT_PARTY" in by_b["item"]["permission_basis"]
    assert "ACCOUNT_CONTROLLER" in by_subject["item"]["permission_basis"]
    # B is a contract party but not the controller of user:subject's account: the raw cash
    # read / availability must be redacted for B, while subject sees their own reading.
    assert by_b["item"]["snapshot"]["payload_redacted"] is True
    assert by_subject["item"]["snapshot"]["payload_redacted"] is False
    cond_b = by_b["item"]["snapshot"]["payload"]["condition_evidence"]
    cond_s = by_subject["item"]["snapshot"]["payload"]["condition_evidence"]
    assert cond_b.get("redacted") is True
    assert "insufficient_permission" in _texts(cond_b)
    assert cond_s.get("redacted") is not True
    # Neither the redacted nor raw view is available to an outsider.
    assert svc.reference_receipt("user:mallory", event_id=rule_event)["status"] == "UNAUTHORIZED"
    assert svc.reference_receipt("user:alice", event_id=rule_event)["status"] == "UNAUTHORIZED"

    # The receipt can be referenced as an evidence pack item and packed with a party's intel.
    pack = svc.build_pack(
        "user:b",
        items=[
            {"event_id": settled_event, "label": "培训服务费结算凭证"},
            {"event_id": rule_event, "label": "规则执行与实付凭证"},
        ],
        purpose="DISPUTE",
        title="receipts",
    )
    assert pack["ok"] is True
    assert pack["dedupe"]["unique_source_groups"] == 2  # two distinct contract events are not merged
    assert pack["items"][0]["version_id"] == settled_event
    trace = svc.trace_pack(pack["pack"]["pack_id"], "user:b")
    assert all(i["source_check"]["source_status"] == "OK" for i in trace["items"])
    assert all(i["source_check"]["digest_match"] is True for i in trace["items"])


# ---------------------------------------------------------------------------
# 2. 迟到的举报: B's private materials -> case -> challenge -> independent review
# ---------------------------------------------------------------------------


def _open_late_report_case(att, *, request_key: str) -> str:
    request = base_request(
        mode="EXCEPTION",
        obs_start=T1,
        obs_end=T2,
        fee=0.0,
        guarantee_limit=0.0,
        challenge_window_seconds=7200,
    )
    request["authorized_readers"] = ["user:b"]
    request["allowed_material_submitters"] = ["user:b"]
    request["challenge_policy"] = {"eligible": ["ANY"], "max_challenges": 3}
    request["adapter_policy"]["review_use_case_materials"] = True
    return open_case(att, request=request, request_key=request_key, now=T1)


def _build_late_report_world(env):
    """B's private library, the real payment receipt, a chat statement and C's report."""
    env.set_time(T1)
    news = _news()
    contracts = ContractService(SqliteEventStore())
    chat = ChatService(event_store=SqliteEventStore())
    att = env.service()
    svc = NewsEvidenceService(event_store=SqliteEventStore(), attestation=att)

    # --- private intel 1: same card, original + same-source retelling -----------------
    card1, v1 = _mk_card(
        news,
        actor="user:informant",
        text="培训报名表：乙所在公司为三名员工报名“竞争情报与技术支持”课程，讲师来自咨询公司。",
        at=T1,
    )
    v2, _ = news.emit_variant(
        card_id=card1,
        author_id="user:reporter",
        text="转述：乙公司三名员工参加技术支持课程，讲师来自咨询公司。",
        parent_variant_id=v1,
        now=T1,
    )
    _deliver(news, v1, "user:b", at=T1, frm="user:informant")
    _deliver(news, v2, "user:b", at=T1, frm="user:reporter")

    # --- private intel 2: independent source -------------------------------------------
    card2, v3 = _mk_card(
        news,
        actor="user:informant2",
        text="付款回单：咨询公司向培训讲师支付 50,000，备注“技术支持培训”。",
        at=T1,
    )
    _deliver(news, v3, "user:b", at=T1, frm="user:informant2")

    # --- formal announcement (public broadcast) ----------------------------------------
    card_pub, v_pub = _mk_card(
        news, actor="system", text="正式公告：本季度合规培训采购完成。", kind="DISCLOSURE", at=T1_30
    )
    news.follow(follower_id="user:b", followee_id="system")
    news.broadcast_variant(
        variant_id=v_pub, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="system", now=T1_30
    )

    # --- B's purchased intel: ownership basis, may be explicitly disclosed --------------
    card_own, v_own = _mk_card(
        news, actor="user:informant3", text="匿名线人提供：培训项目内部排班表与课程签到。", at=T1
    )
    _deliver(news, v_own, "user:b", at=T1, reason="PURCHASED", frm="user:informant3")
    news.grant_ownership(card_id=card_own, to_user_id="user:b", granter_id="user:informant3", now=T1)

    # --- real payment receipt: B is a contract party as the training vendor ------------
    cid = contracts.create_contract(
        kind="SERVICE",
        title="技术培训服务采购",
        terms={
            "transfers": [
                {"from": "user:subject", "to": "user:b", "asset_type": "CASH", "symbol": "CASH", "quantity": 50000}
            ],
            "note": "training service fee",
        },
        parties=["user:subject", "user:b"],
        required_signers=["user:subject", "user:b"],
        actor_id="user:subject",
    )
    contracts.sign_contract(contract_id=cid, signer="user:subject")
    contracts.sign_contract(contract_id=cid, signer="user:b")
    contracts.activate_contract(contract_id=cid, actor_id="user:subject")
    contracts.settle_contract(contract_id=cid, actor_id="user:subject")
    settle_event = _event_id(cid, "contract.settled")

    # --- chat history: 乙's false private statement; informant identity working paper ---
    env.fund("user:informant", 100000.0)
    pm_subject, _ = chat.open_pm(requester_id="user:b", target_id="user:subject")
    subject_msg = chat.send_pm_message(
        thread_id=pm_subject.thread_id,
        sender_id="user:subject",
        message_type="TEXT",
        content="那批培训只是普通客户支持，我们从未向竞争者提供技术支持。",
    )
    subject_msg_id = str(subject_msg.payload["message_id"])
    pm_informant, _ = chat.open_pm(requester_id="user:b", target_id="user:informant")
    informant_msg = chat.send_pm_message(
        thread_id=pm_informant.thread_id,
        sender_id="user:informant",
        message_type="TEXT",
        content="我是培训项目内部人员，报名表和讲师安排均由我经手。",
    )
    informant_msg_id = str(informant_msg.payload["message_id"])

    # --- C's initial report: exception triggered by the client, no negative signal ------
    case_id = _open_late_report_case(att, request_key="late-report-case")
    att.submit_material(
        case_id=case_id,
        actor_id="user:client",
        title="C 的初步核验材料",
        text="乙方说明：仅为普通客户支持。",
        content={"trigger": True},  # trigger only; no decisive signal
        request_key="late-report-trigger",
        now=T1,
    )
    env.set_time(T1_30)
    report = att.tick(now=T1_30)
    claim_id = report["exception_reports"][0]["claim_id"]
    claim = att.get_claim("user:b", claim_id)
    assert claim["conclusion"] == CONCLUSION_NOT_FOUND
    assert claim["challengeable_until"] and claim["challengeable_until"] >= T2

    # --- B's statements (assertion-only materials) --------------------------------------
    decl_b = svc.declare(
        "user:b",
        text="我的判断：付款回单与培训报名表对应同一批培训；乙的“普通客户支持”说法不实。",
        declared_at=T1_30,
        subject_ref="user:subject",
    )
    draft_b = svc.declare(
        "user:b",
        text="内部工作假设：乙通过咨询公司包装技术支持，待核实讲师身份。",
        declared_at=T1_30,
    )
    assert decl_b["ok"] and draft_b["ok"]
    return {
        "news": news,
        "contracts": contracts,
        "att": att,
        "svc": svc,
        "case_id": case_id,
        "claim_id": claim_id,
        "settle_event": settle_event,
        "subject_msg_id": subject_msg_id,
        "informant_msg_id": informant_msg_id,
        "decl_b_id": decl_b["declaration"]["declaration_id"],
        "draft_b_id": draft_b["declaration"]["declaration_id"],
        "v1": v1,
        "v2": v2,
        "v3": v3,
        "v_pub": v_pub,
        "v_own": v_own,
        "card1": card1,
        "card_own": card_own,
        "cid": cid,
    }


def test_late_report_prototype_material_scopes_versions_and_review(env):
    env.new_room()
    world = _build_late_report_world(env)
    svc = world["svc"]
    att = world["att"]
    case_id = world["case_id"]
    claim_id = world["claim_id"]

    facts_before = (_count_if_exists("company_facts"), _count_if_exists("world_fact_records"))
    ownership_before = _count_if_exists("news_ownership")
    deliveries_before = _count_if_exists("news_deliveries")
    events_before = _count_if_exists("events")

    # Build B's evidence pack from B's private library + the real receipt + chat statements.
    pack = svc.build_pack(
        "user:b",
        items=[
            {"variant_id": world["v1"], "label": "培训报名表（原件）"},
            {"variant_id": world["v2"], "label": "同源转述（培训报名表）"},
            {"variant_id": world["v3"], "label": "付款回单线索（独立来源）"},
            {"event_id": world["settle_event"], "label": "技术培训服务采购合约结算凭证"},
            {"variant_id": world["v_pub"], "label": "正式公告（公开）"},
            {"claim_id": claim_id, "label": "C 的初步核验意见"},
            {"message_id": world["subject_msg_id"], "label": "乙的私人陈述（声明材料）"},
            {"kind": "declaration", "declaration_id": world["decl_b_id"], "label": "B 的说明（声明材料）"},
            {"message_id": world["informant_msg_id"], "label": "线人身份底稿", "sharing": "REVIEWER_ONLY"},
            {"kind": "declaration", "declaration_id": world["draft_b_id"], "label": "B 的工作底稿", "draft": True},
            {"variant_id": world["v_own"], "label": "B 购买的排班表情报"},
        ],
        purpose="CASE",
        case_id=case_id,
        title="迟到的举报：证据包",
        summary="B 收集的培训课程、付款凭证、同源转述、私人陈述与底稿",
    )
    assert pack["ok"] is True, pack
    pid = pack["pack"]["pack_id"]
    assert pack["pack"]["item_count"] == 11
    assert pack["pack"]["source_group_count"] == 9
    assert pack["pack"]["independent_group_count"] == 9
    assert pack["dedupe"] == {
        "total_items": 11,
        "unique_source_groups": 9,
        "duplicate_items": 2,
        "independent_group_count": 9,
    }
    groups = {g["source_group"]: g for g in pack["source_groups"]}
    # Same card: original + same-source retelling share one group; B's statement + draft share one group.
    assert len(groups[f"news:{world['card1']}"]["item_ids"]) == 2
    assert len(groups["author:user:b"]["item_ids"]) == 2
    assert groups["attestation:registry:default"]["count"] == 1
    assert len(groups) == 9

    v1_item = _find_item(pack, version_id=world["v1"])
    v2_item = _find_item(pack, version_id=world["v2"])
    v3_item = _find_item(pack, version_id=world["v3"])
    receipt_item = _find_item(pack, version_id=world["settle_event"])
    pub_item = _find_item(pack, version_id=world["v_pub"])
    claim_item = _find_item(pack, version_id=claim_id)
    subject_msg_item = _find_item(pack, version_id=world["subject_msg_id"])
    informant_msg_item = _find_item(pack, version_id=world["informant_msg_id"])
    draft_item = _find_item(pack, kind="declaration", version_id=world["draft_b_id"])
    owned_item = _find_item(pack, version_id=world["v_own"])
    assert claim_item["assertion_only"] is True and claim_item["permission_basis"] == ["CASE_READER"]
    assert subject_msg_item["assertion_only"] is True
    assert subject_msg_item["permission_basis"] == ["PM_PARTICIPANT"]
    assert subject_msg_item["permissions"]["public_disclosure"] is False  # recipient, not sender
    assert informant_msg_item["sharing"] == "REVIEWER_ONLY"
    assert draft_item["draft"] is True and draft_item["sharing"] == "WITHHOLD"
    assert pub_item["permission_basis"] == ["PUBLIC_BROADCAST"] and pub_item["visibility_class"] == "PUBLIC"
    assert {"OWNERSHIP", "INBOX", "PURCHASED"}.issubset(set(owned_item["permission_basis"]))
    assert owned_item["permissions"]["resale"] is True
    assert "CONTRACT_PARTY" in receipt_item["permission_basis"]
    assert v1_item["snapshot"]["version_relation"] == "original"
    assert v2_item["snapshot"]["version_relation"] == "retelling"
    assert v3_item["source_group"] == f"news:{_card_of(world['v3'], world['news'])}" and v3_item["source_group"] != v1_item["source_group"]

    trace = svc.trace_pack(pid, "user:b")
    assert trace["ok"] is True
    assert trace["corroboration"]["independent_group_count"] == 9
    assert trace["corroboration"]["independent_corroboration"] is True
    assert trace["facts_established"] == []
    assert trace["truth_status"] == "NOT_ADJUDICATED"
    assert len(trace["assertions"]) == 5  # claim + two chats + B declaration + draft declaration
    assert set(trace["assertion_only_item_ids"]) == {
        claim_item["item_id"], subject_msg_item["item_id"], informant_msg_item["item_id"],
        _find_item(pack, version_id=world["decl_b_id"])["item_id"], draft_item["item_id"],
    }
    # Same-source items are one group; the report claim is not silently treated as fact.
    assert trace["dedupe"]["duplicate_items"] == 2

    # --- Submit the pack into the case through the real submit_material interface ------
    signals = {v3_item["item_id"]: ["violation"], receipt_item["item_id"]: ["violation"]}
    sub = svc.submit_pack_to_case(pid, case_id=case_id, actor_id="user:b", adapter_signals=signals)
    assert sub["ok"] is True, sub
    assert sub["status"] == "OK" and sub["idempotent"] is False
    item_map = sub["item_material_map"]
    case_item_ids = [
        v1_item["item_id"], v2_item["item_id"], v3_item["item_id"], receipt_item["item_id"],
        pub_item["item_id"], claim_item["item_id"], subject_msg_item["item_id"],
        _find_item(pack, version_id=world["decl_b_id"])["item_id"], owned_item["item_id"],
    ]
    # 9 case-visible materials + 1 reviewer-only material; drafts are never submitted.
    assert set(item_map) == set(case_item_ids) | {informant_msg_item["item_id"]}
    assert sub["withheld_item_ids"] == [draft_item["item_id"]]
    assert sub["audience_counts"] == {"CASE": 9, "REVIEWER_ONLY": 1, "SERVICE_ONLY": 0, "PRIVATE": 0}
    assert set(sub["manifests"]) == {"CASE", "REVIEWER"}
    assert informant_msg_item["item_id"] in sub["manifests"]["REVIEWER"]["item_ids"]
    assert informant_msg_item["item_id"] not in sub["manifests"]["CASE"]["item_ids"]
    assert draft_item["item_id"] not in sub["manifests"]["REVIEWER"]["item_ids"]
    # Submission wrote no fact and did not transfer ownership/inbox copies.
    assert (_count_if_exists("company_facts"), _count_if_exists("world_fact_records")) == facts_before
    assert _count_if_exists("news_ownership") == ownership_before
    assert _count_if_exists("news_deliveries") == deliveries_before
    assert svc.reference_variant("user:b", variant_id=world["v1"])["ok"] is True
    assert svc.get_pack(pid, "user:b")["items"][0]["snapshot"]["text"].startswith("培训报名表")

    # --- Read scopes: B (submitter/reader), C (issuing service), D (reviewer), mallory --
    case_item_materials = {item_map[i] for i in case_item_ids}
    reviewer_only_material = item_map[informant_msg_item["item_id"]]
    case_manifest_id = sub["manifests"]["CASE"]["material_id"]
    reviewer_manifest_id = sub["manifests"]["REVIEWER"]["material_id"]
    draft_material_absent = draft_item["item_id"] not in item_map

    c_mats = att.list_materials("registry:default", case_id, include_content=True)
    c_ids = {m["material_id"] for m in c_mats}
    d_mats = att.list_materials("registry:review", case_id, include_content=True)
    d_ids = {m["material_id"] for m in d_mats}
    b_mats = att.list_materials("user:b", case_id, include_content=True)
    b_ids = {m["material_id"] for m in b_mats}
    assert case_manifest_id in c_ids and reviewer_manifest_id not in c_ids
    assert reviewer_only_material not in c_ids
    assert reviewer_only_material in d_ids and reviewer_manifest_id in d_ids
    assert reviewer_only_material in b_ids and case_manifest_id in b_ids and reviewer_manifest_id in b_ids
    assert case_item_materials.issubset(c_ids)  # all CASE item materials are readable by C
    assert set(item_map.values()).issubset(d_ids)
    assert draft_material_absent
    # C's case view contains no draft/or reviewer-only content (no working-paper leak).
    c_blob = _texts(c_mats)
    assert "内部工作假设" not in c_blob and draft_item["item_id"] not in c_blob
    assert "我是培训项目内部人员" not in c_blob and reviewer_only_material not in c_blob
    assert "internal working" not in c_blob
    d_blob = _texts(d_mats)
    assert "我是培训项目内部人员" in d_blob  # D (reviewer) can read the protected source material
    assert "内部工作假设" not in d_blob and draft_item["item_id"] not in d_blob  # drafts are never submitted
    # C's own report material and all case items remain readable; the case manifest carries versions/groups.
    c_manifest = att.get_material("registry:default", case_manifest_id)
    manifest_content = c_manifest["content"]
    assert manifest_content["schema"] == "news_evidence.manifest.v1"
    assert manifest_content["audience"] == "CASE" and manifest_content["item_count"] == 9
    assert set(manifest_content["assertion_only_item_ids"]) == {
        claim_item["item_id"], subject_msg_item["item_id"], _find_item(pack, version_id=world["decl_b_id"])["item_id"]
    }
    assert manifest_content["facts_established"] == []
    manifest_items = {i["item_id"]: i for i in manifest_content["items"]}
    assert set(manifest_items) == set(case_item_ids)
    assert manifest_items[v1_item["item_id"]]["version_id"] == world["v1"]
    assert manifest_items[v1_item["item_id"]]["content_digest"] == v1_item["content_digest"]
    assert manifest_items[v1_item["item_id"]]["source_group"] == manifest_items[v2_item["item_id"]]["source_group"]
    assert manifest_items[v2_item["item_id"]]["version_id"] == world["v2"]
    assert manifest_items[receipt_item["item_id"]]["version_id"] == world["settle_event"]
    assert manifest_items[claim_item["item_id"]]["assertion_only"] is True
    assert manifest_content["dedupe"] == {
        "total_items": 9,
        "unique_source_groups": 8,
        "duplicate_items": 1,
        "independent_group_count": 8,
    }
    # The reviewer-only manifest is complete, including the protected source at its version/digest.
    rv_manifest = att.get_material("registry:review", reviewer_manifest_id)["content"]
    assert rv_manifest["audience"] == "REVIEWER" and rv_manifest["item_count"] == 10
    assert rv_manifest["dedupe"]["unique_source_groups"] == 9
    rv_manifest_items = {i["item_id"]: i for i in rv_manifest["items"]}
    assert rv_manifest_items[informant_msg_item["item_id"]]["version_id"] == world["informant_msg_id"]
    assert rv_manifest_items[informant_msg_item["item_id"]]["source_group"] == "author:user:informant"
    assert draft_item["item_id"] not in rv_manifest_items
    # C cannot read the protected material; the denial is the same generic error for missing ids.
    with pytest.raises(AttestationNotFoundError):
        att.get_material("registry:default", reviewer_only_material)
    with pytest.raises(AttestationNotFoundError):
        att.get_material("registry:default", str(uuid4()))
    assert att.get_material("registry:review", reviewer_only_material)["content"]["version_id"] == world["informant_msg_id"]
    assert att.get_material("user:b", reviewer_only_material)["content"]["version_id"] == world["informant_msg_id"]
    # Every case-readable item material identifies the exact version, digest and same-source group.
    for item_id, material_id in item_map.items():
        if material_id == reviewer_only_material:
            continue
        material = att.get_material("registry:default", material_id)
        content = material["content"]
        assert content["schema"] == "news_evidence.material.v1"
        assert content["pack_id"] == pid and content["item_id"] == item_id
        assert content["version_id"] and content["content_digest"] and content["source_group"]
        assert content["facts_established"] == []
    # Mallory has no case, pack or material access.
    with pytest.raises(AttestationNotFoundError):
        att.list_materials("user:mallory", case_id)
    with pytest.raises(AttestationNotFoundError):
        att.get_case("user:mallory", case_id)
    assert svc.get_pack(pid, "user:mallory")["status"] == "UNAUTHORIZED"
    assert svc.trace_pack(pid, "user:mallory")["status"] == "UNAUTHORIZED"

    # --- Idempotent submission and key conflict ----------------------------------------
    sub_again = svc.submit_pack_to_case(pid, case_id=case_id, actor_id="user:b", adapter_signals=signals)
    assert sub_again["ok"] is True and sub_again["idempotent"] is True
    assert sub_again["submission_id"] == sub["submission_id"]
    assert sub_again["material_ids"] == sub["material_ids"]
    keyed = svc.submit_pack_to_case(pid, case_id=case_id, actor_id="user:b", adapter_signals=signals, request_key="late-report-submit")
    assert keyed["ok"] is True
    conflict = svc.submit_pack_to_case(
        pid, case_id=case_id, actor_id="user:b", adapter_signals={v3_item["item_id"]: ["breach"]}, request_key="late-report-submit"
    )
    assert conflict["status"] == "CONFLICT"

    # --- Challenge: only case-visible material is indexed; C may read the challenge -----
    spec = svc.challenge_material_spec(pid, actor_id="user:b", grounds="迟到的举报：培训、付款与乙的虚假陈述。")
    assert spec["ok"] is True
    summary = spec["material"]
    assert set(summary["content"]["items"][0]) >= {"item_id", "version_id", "content_digest", "source_group"}
    assert {i["item_id"] for i in summary["content"]["items"]} == set(case_item_ids)
    assert "内部工作假设" not in _texts(summary) and "我是培训项目内部人员" not in _texts(summary)
    assert summary["content"]["dedupe"]["independent_group_count"] == 8
    env.set_time(T2)
    challenge = att.submit_challenge(
        case_id=case_id,
        challenger_id="user:b",
        grounds="迟到的举报：培训、付款与乙的虚假陈述。",
        request_key="late-report-challenge",
        claim_id=claim_id,
        materials=[summary],
        now=T2,
    )
    assert challenge["status"] == "OPEN", challenge
    challenge_id = challenge["challenge_id"]
    c_after_challenge = {m["material_id"] for m in att.list_materials("registry:default", case_id)}
    d_before_review = att.list_materials("registry:review", case_id)
    d_ids_before_review = {m["material_id"] for m in d_before_review}
    assert (case_item_materials | {case_manifest_id}).issubset(c_after_challenge)
    assert "内部工作假设" not in _texts(att.list_materials("registry:default", case_id))

    # --- Independent reviewer D overturns C using the submitted case materials ----------
    env.set_time(T2_10)
    review = att.review_challenge(challenge_id, actor_id="registry:review", now=T2_10)
    assert review["status"] == CHALLENGE_OVERTURNED, review
    assert review["ruling"] == CHALLENGE_OVERTURNED
    new_claim_id = review["claim_id"]
    assert new_claim_id and new_claim_id != claim_id
    # The ruling detail is the finance settlement record; the substantive outcome is the
    # replacement statement.  FOUND is only reachable if the reviewer read B's two annotated
    # case-origin pack items: neither the trigger material nor the challenge summary carries a signal.
    finance = review["challenge"]["ruling_detail"]
    assert finance.get("finance_settled") is True and finance.get("finance_outcome") == "OVERTURNED"
    assert att.adapter_call_count(case_id=case_id) == 2  # initial report + independent review
    new_claim = att.get_claim("user:b", new_claim_id)
    assert new_claim["conclusion"] == CONCLUSION_FOUND
    old_claim = att.get_claim("user:b", claim_id)
    assert old_claim["validity_status"] == "SUPERSEDED"
    assert old_claim["superseded_by_claim_id"] == new_claim_id
    # Both statements remain traceable; the original is not deleted.
    assert att.get_claim("user:b", claim_id)["conclusion"] == CONCLUSION_NOT_FOUND

    # --- C/B/D read scopes stay the same after review; drafts never enter the case ------
    c_mats_after = {m["material_id"] for m in att.list_materials("registry:default", case_id)}
    d_mats_after = {m["material_id"] for m in att.list_materials("registry:review", case_id, include_content=True)}
    assert reviewer_only_material not in c_mats_after
    assert reviewer_only_material in d_mats_after
    c_blob_after = _texts(att.list_materials("registry:default", case_id, include_content=True))
    assert "内部工作假设" not in c_blob_after and "我是培训项目内部人员" not in c_blob_after
    assert "内部工作假设" not in _texts(att.list_materials("registry:review", case_id, include_content=True))
    # C's statement is no longer public-disclosable through the evidence pack (attestation authority only).
    denied_claim_disclosure = svc.disclose(pid, actor_id="user:b", scope_type="PUBLIC", item_ids=[claim_item["item_id"]])
    assert denied_claim_disclosure["status"] == "UNAUTHORIZED"
    # B's own purchased item can be explicitly disclosed; the case and drafts are unaffected.
    owner_disclosure = svc.disclose(pid, actor_id="user:b", scope_type="PUBLIC", item_ids=[owned_item["item_id"]])
    assert owner_disclosure["ok"] is True and owner_disclosure["disclosed_item_ids"] == [owned_item["item_id"]]
    public_view = svc.get_pack(pid, "user:mallory")
    assert public_view["ok"] is True and [i["item_id"] for i in public_view["items"]] == [owned_item["item_id"]]
    assert "内部工作假设" not in _texts(public_view) and "培训报名表" not in _texts(public_view)
    assert "我是培训项目内部人员" not in _texts(public_view)
    # No world/company fact was created by the whole flow.
    assert (_count_if_exists("company_facts"), _count_if_exists("world_fact_records")) == facts_before
    # Evidence submission/challenge/review did not change news ownership or inbox copies
    # (the only event-driven change outside evidence tables is the ownership grant from setup).
    assert _count_if_exists("news_ownership") == ownership_before
    assert _count_if_exists("news_deliveries") == deliveries_before
    assert _count_if_exists("events") >= events_before


def _card_of(variant_id: str, news: NewsService) -> str:
    row = get_connection().execute("SELECT card_id FROM news WHERE variant_id = ?", (variant_id,)).fetchone()
    return str(row["card_id"]) if row else ""


# ---------------------------------------------------------------------------
# 3. Multiple packs, CASE scope, insufficient/denied submissions and restart
# ---------------------------------------------------------------------------


def test_multi_pack_case_disclosure_insufficient_and_restart(env):
    env.new_room()
    env.set_time(T1)
    news = _news()
    att = env.service()
    svc = NewsEvidenceService(event_store=SqliteEventStore(), attestation=att)

    # One owned (disclosable) intel version and one inbox-only (not publicly disclosable) version.
    card_own, v_own = _mk_card(news, actor="user:b", text="owned intel: schedule")
    _deliver(news, v_own, "user:b", frm="user:b")
    news.grant_ownership(card_id=card_own, to_user_id="user:b", granter_id="user:b", now=T1)
    card_in, v_in = _mk_card(news, actor="user:informant", text="inbox intel: anonymous tip")
    _deliver(news, v_in, "user:b", at=T1)
    draft = svc.declare("user:b", text="draft observation", declared_at=T1)

    # A real case where B is an authorised reader (CASE-scope disclosure requires case access).
    request = base_request(mode="NO_OBJECTION", obs_start=T1, obs_end=T2, challenge_window_seconds=3600)
    request["authorized_readers"] = ["user:b"]
    case_id = open_case(att, request=request, request_key="multi-pack-case", now=T1)

    pack_public = svc.build_pack(
        "user:b", items=[{"variant_id": v_own}, {"variant_id": v_in}], purpose="DISPUTE", title="public pack"
    )
    pack_case = svc.build_pack(
        "user:b",
        items=[
            {"variant_id": v_own, "label": "owned"},
            {"variant_id": v_in, "label": "inbox"},
            {"kind": "declaration", "declaration_id": draft["declaration"]["declaration_id"], "draft": True},
        ],
        purpose="CASE",
        case_id=case_id,
        title="case pack",
    )
    assert pack_public["ok"] and pack_case["ok"]
    assert pack_public["pack"]["pack_id"] != pack_case["pack"]["pack_id"]
    # Multiple packs reference the same version independently; each has its own digest and items.
    assert pack_public["items"][0]["content_digest"] == pack_case["items"][0]["content_digest"]
    assert pack_public["pack"]["pack_digest"] != pack_case["pack"]["pack_digest"]
    own_item = pack_case["items"][0]
    in_item = pack_case["items"][1]
    draft_item = pack_case["items"][2]

    # CASE-scope disclosure: the case client (a case reader) sees only the explicitly selected items;
    # an outsider and a non-reader get the generic denial; the draft is never included by default.
    case_disclosure = svc.disclose(
        pack_case["pack"]["pack_id"], actor_id="user:b", scope_type="CASE", scope_ref=case_id, item_ids=[own_item["item_id"], in_item["item_id"]]
    )
    assert case_disclosure["ok"] is True
    client_view = svc.get_pack(pack_case["pack"]["pack_id"], "user:client")
    assert client_view["ok"] is True and client_view["view"] == "DISCLOSED_PARTIAL"
    assert {i["item_id"] for i in client_view["items"]} == {own_item["item_id"], in_item["item_id"]}
    assert draft_item["item_id"] not in _texts(client_view)
    assert svc.get_pack(pack_case["pack"]["pack_id"], "user:mallory")["status"] == "UNAUTHORIZED"
    assert svc.get_pack(pack_case["pack"]["pack_id"], "public")["status"] == "UNAUTHORIZED"
    # CASE scope requires case access for the discloser as well.
    card_o, v_o = _mk_card(news, actor="user:informant", text="owner-only intel")
    news.grant_ownership(card_id=card_o, to_user_id="user:owner", granter_id="user:informant", now=T1)
    pack_owner = svc.build_pack("user:owner", items=[{"variant_id": v_o}], purpose="DISPUTE", title="owner pack")
    assert pack_owner["ok"] is True
    assert svc.disclose(pack_owner["pack"]["pack_id"], actor_id="user:owner", scope_type="CASE", scope_ref=case_id)["status"] == "UNAUTHORIZED"
    assert svc.disclose(pack_case["pack"]["pack_id"], actor_id="user:b", scope_type="CASE", scope_ref=str(uuid4()))["status"] == "UNAUTHORIZED"
    # A private inbox-only version cannot be publicly disclosed through a pack by its recipient.
    denied = svc.disclose(pack_public["pack"]["pack_id"], actor_id="user:b", scope_type="PUBLIC", item_ids=[pack_public["items"][1]["item_id"]])
    assert denied["status"] == "UNAUTHORIZED"

    # Submission guards: only the pack owner, only the target case, and never drafts-only.
    assert svc.submit_pack_to_case(pack_case["pack"]["pack_id"], case_id=case_id, actor_id="user:mallory")["status"] == "UNAUTHORIZED"
    assert svc.submit_pack_to_case(pack_case["pack"]["pack_id"], case_id="another-case", actor_id="user:b")["status"] == "CONFLICT"
    draft_only = svc.build_pack(
        "user:b", items=[{"kind": "declaration", "declaration_id": draft["declaration"]["declaration_id"], "draft": True}], purpose="CASE", title="draft only"
    )
    assert draft_only["ok"] is True
    assert svc.submit_pack_to_case(draft_only["pack"]["pack_id"], case_id=case_id, actor_id="user:b")["status"] == "INSUFFICIENT_EVIDENCE"
    assert svc.build_pack("user:b", items=[])["status"] == "INSUFFICIENT_EVIDENCE"
    # Challenge index cannot be built from a pack with no case-visible items.
    assert svc.challenge_material_spec(draft_only["pack"]["pack_id"], actor_id="user:b")["status"] == "INSUFFICIENT_EVIDENCE"

    # Restart/reconnect: the case-scope disclosure and pack remain readable after reopening the room.
    from ifrontier.infra.sqlite.db import close_connection

    close_connection(env.rooms[-1])
    svc2 = NewsEvidenceService(event_store=SqliteEventStore(), attestation=env.service())
    reopened = svc2.get_pack(pack_case["pack"]["pack_id"], "user:client")
    assert reopened["ok"] is True and {i["item_id"] for i in reopened["items"]} == {own_item["item_id"], in_item["item_id"]}
    trace2 = svc2.trace_pack(pack_case["pack"]["pack_id"], "user:b")
    assert trace2["facts_established"] == []
    assert all(i["source_check"]["source_status"] == "OK" for i in trace2["items"])
    assert svc2.get_pack(pack_case["pack"]["pack_id"], "user:mallory")["status"] == "UNAUTHORIZED"
