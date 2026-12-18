"""Real application-layer flow: service -> case -> statement -> evidence -> challenge -> review -> credit/contracts.

Everything runs through the public HTTP routes with strict authentication,
real isolated SQLite rooms, the real ``NewsService``/``ChatService``/
``ContractService`` and the production ``ContractRuleScheduler`` cycle.  No
tick, ruling, trusted timestamp or NPC identity is supplied by the client.

Arrangement (all real ledger movements):
* 甲 (JIA) commissions C's one-period monitoring case; fee and guarantee are
  real (fee escrow + real bond reservation);
* 乙 (YI) pays B 10,000 for training (the receipt B later uses) and signs a
  bound contract paying 甲 20,000 if C's p0 report is finally corrected to
  FOUND;
* B discovers the evidence, builds a pack, and files a late challenge with the
  deposit; the real scheduler issues the p0 report, runs the independent
  review and then executes the attestation-bound contract.
"""

from __future__ import annotations

import json
from typing import Any

from information_api_support import (
    B,
    BASE_CASH,
    BOND_FUNDING,
    BREACH_AMOUNT,
    C,
    C_BOND,
    C_OPERATING,
    CERT_FEE,
    CHALLENGE_DEPOSIT,
    D,
    D0,
    D30,
    D40,
    D70,
    D70_1,
    D_OPERATING,
    GUARANTEE_LIMIT,
    JIA,
    MALLORY,
    OVERTURN_CLIENT_SHARE,
    OVERTURN_PAYOUT,
    OVERTURN_SERVICE_FEE,
    SPONSOR,
    TRAINING_FEE,
    YI,
    bound_contract_body,
    count,
    info_env,  # noqa: F401 - pytest fixture
    monitoring_request,
    rows,
    source_grounds,
)

# ---------------------------------------------------------------------------
# small HTTP helpers
# ---------------------------------------------------------------------------


def _post(env, path: str, body: dict[str, Any], *, actor: str, room: str | None = None):
    return env.client.post(path, json=body, headers=env.auth(actor, room=room))


def _get(env, path: str, *, actor: str, room: str | None = None, params: dict[str, Any] | None = None):
    return env.client.get(path, headers=env.auth(actor, room=room), params=params)


def _create_case(env) -> tuple[str, str]:
    """Fund the bond (real transfer), request a default-agency quote, accept it."""
    env.set_time(D0)
    env.fund_bond(BOND_FUNDING)
    assert env.cash(C_BOND) == BOND_FUNDING
    assert env.cash(SPONSOR) == BASE_CASH[SPONSOR] - BOND_FUNDING

    requested = _post(
        env,
        "/information/attestation/requests",
        {
            "service_id": C,
            "request": monitoring_request(),
            "request_key": "jia-quote-1",
        },
        actor=JIA,
    )
    assert requested.status_code == 200, requested.text
    body = requested.json()
    assert body["status"] == "OFFERED"
    assert body["auto_accepted"] is True
    assert body["auto_accept"]["operator_id"] == C
    assert body["auto_accept"]["decision"] == "ACCEPT"
    assert body["quote"]["client_id"] == JIA
    quote_id = body["quote_id"]

    accepted = _post(
        env,
        f"/information/attestation/requests/{quote_id}/accept",
        {"request_key": "jia-accept-1"},
        actor=JIA,
    )
    assert accepted.status_code == 200, accepted.text
    accepted_body = accepted.json()
    assert accepted_body["status"] == "OPEN"
    assert accepted_body["case"]["case_id"] == accepted_body["case_id"]
    assert accepted_body["case"]["client_id"] == JIA
    assert accepted_body["case"]["mode"] == "PERIODIC"
    return quote_id, accepted_body["case_id"]


def _select_item(pack: dict[str, Any], *, version_id: str | None = None, kind: str | None = None) -> str:
    for item in pack["items"]:
        if version_id is not None and item.get("version_id") != version_id:
            continue
        if kind is not None and item.get("kind") != kind:
            continue
        return str(item["item_id"])
    raise AssertionError(f"pack item not found: version={version_id!r} kind={kind!r}")


# ---------------------------------------------------------------------------
# Full player path
# ---------------------------------------------------------------------------


def test_full_player_path_service_case_statement_evidence_challenge_review_credit_and_contract(info_env):
    env = info_env
    room = env.room1
    client = env.client

    # Initial balances: test accounts start with ordinary player funds; the
    # default agency accounts start at zero (real bond funding comes next).
    for actor, cash in BASE_CASH.items():
        assert env.cash(actor) == cash
    for account in (C_BOND, C_OPERATING, D_OPERATING, "registry:review:bond"):
        assert env.cash(account) == 0.0

    # 1) Service discovery is read-only and returns the registered default world.
    services = _get(env, "/information/attestation/services", actor=B)
    assert services.status_code == 200, services.text
    ids = {item["service_id"] for item in services.json()["items"]}
    assert {C, D} <= ids

    # 2) Default agency: commission -> deterministic auto-offer -> client accepts.
    quote_id, case_id = _create_case(env)
    assert env.cash(JIA) == BASE_CASH[JIA] - CERT_FEE
    assert env.cash(C_OPERATING) == 0.0
    escrow_row = rows(room, "SELECT escrow_account FROM attestation_cases WHERE case_id = ?", (case_id,))
    escrow_account = str(escrow_row[0]["escrow_account"])
    assert env.cash(escrow_account) == CERT_FEE
    reservation = rows(
        room,
        "SELECT status, amount, consumed_amount FROM attestation_bond_reservations "
        "WHERE ref_kind = 'CASE' AND ref_id = ?",
        (case_id,),
    )
    assert len(reservation) == 1
    assert reservation[0]["status"] == "ACTIVE"
    assert float(reservation[0]["amount"]) == GUARANTEE_LIMIT

    # 3) 乙 creates a real RULES contract bound to C's p0 report (existing HTTP
    #    contract routes; no new DSL).  It pays 甲 only when the binding resolves
    #    to ACCEPTED (FOUND, following corrections).
    bound = bound_contract_body(contract_id_case=case_id)
    created = client.post("/contracts/create", headers=env.auth(YI), json=bound)
    assert created.status_code == 200, created.text
    bound_cid = created.json()["contract_id"]
    for signer in (YI, JIA):
        signed = client.post(
            f"/contracts/{bound_cid}/sign",
            headers=env.auth(signer),
            json={"signer": signer},
        )
        assert signed.status_code == 200, signed.text
    activated = client.post(
        f"/contracts/{bound_cid}/activate", headers=env.auth(YI), json={"actor_id": YI}
    )
    assert activated.status_code == 200, activated.text

    # Before any statement: binding resolves readably for a contract party but
    # no conclusion is accepted yet; a non-party gets a generic 404.
    before = _get(env, f"/information/contracts/{bound_cid}/attestation-bindings", actor=YI)
    assert before.status_code == 200, before.text
    before_body = before.json()["binding"]
    assert before_body["resolved"] is False
    assert before_body["accepted"] is False
    assert before_body["generic"] is False
    non_party_binding = _get(
        env, f"/information/contracts/{bound_cid}/attestation-bindings", actor=MALLORY
    )
    assert non_party_binding.status_code == 404, non_party_binding.text
    assert non_party_binding.json()["detail"] == "resource not found or not accessible"

    # 4) Day 30: the scheduler issues C's p0 report from no intake materials
    #    (empty_materials_conclusion=NOT_FOUND, a neutral procedural outcome).
    #    The bound contract is evaluated in the same real cycle; it does not pay.
    env.set_time(D30)
    cycle = env.run_scheduler_cycle()
    assert cycle["attestation"]["reports_issued"] == 1
    assert cycle["attestation"]["adapter_calls"] == 1
    assert cycle["contracts"]["completed"] == 1
    assert env.cash(YI) == BASE_CASH[YI]
    assert env.cash(JIA) == BASE_CASH[JIA] - CERT_FEE

    case_view = _get(env, f"/information/attestation/cases/{case_id}", actor=JIA)
    assert case_view.status_code == 200, case_view.text
    case_body = case_view.json()["case"]
    assert case_body["client_id"] == JIA
    assert case_body["status"] == "ISSUED"
    assert case_body["claims"] and len(case_body["claims"]) == 1
    p0_claim_id = str(case_body["claims"][0]["claim_id"])
    assert case_body["claims"][0]["conclusion"] == "NOT_FOUND"
    assert case_body["claims"][0]["validity_status"] == "ACTIVE"
    assert case_body["claims"][0]["challengeable_until"] is not None
    assert case_body["challenges"] == []
    # The fee escrow was released to C's operating account on the first report.
    assert env.cash(escrow_account) == 0.0
    assert env.cash(C_OPERATING) == CERT_FEE

    claims = _get(env, f"/information/attestation/cases/{case_id}/claims", actor=B)
    assert claims.status_code == 200, claims.text
    assert [item["claim_id"] for item in claims.json()["items"]] == [p0_claim_id]
    claim_as_b = _get(env, f"/information/attestation/claims/{p0_claim_id}", actor=B)
    assert claim_as_b.status_code == 200, claim_as_b.text
    assert claim_as_b.json()["claim"]["claim_id"] == p0_claim_id
    assert claim_as_b.json()["claim"]["conclusion"] == "NOT_FOUND"
    # A non-reader cannot see the private statement (not publicly disclosed).
    assert _get(env, f"/information/attestation/claims/{p0_claim_id}", actor=MALLORY).status_code == 404
    assert _get(env, f"/information/attestation/cases/{case_id}", actor=MALLORY).status_code == 404

    # The once-only bound rule was evaluated as NOT_ACCEPTED and did not pay.
    # The scheduled tick deliberately does not grow the event log for a
    # non-executed rule; the contract remains ACTIVE for the later corrected
    # version.
    bound_events = rows(
        room,
        "SELECT event_id, event_type, payload_json FROM events WHERE contract_id = ? ORDER BY rowid",
        (bound_cid,),
    )
    rule_rows = [
        json.loads(row["payload_json"])
        for row in bound_events
        if "rule_executed" in str(row["event_type"]).lower().replace(".", "_")
    ]
    assert rule_rows == []
    contract_row = rows(room, "SELECT status FROM contracts WHERE contract_id = ?", (bound_cid,))[0]
    assert contract_row["status"] == "ACTIVE"
    rule_events = _get(env, f"/contracts/{bound_cid}/rule_events", actor=YI)
    assert rule_events.status_code == 200 and rule_events.json()["items"] == []

    # 5) Day 40: 乙 pays B 10,000 for training (real receipt event), B's
    #    private intel and chat statements exist, and B records two declarations
    #    through the application route (assertion-only).
    env.set_time(D40)
    holdings = env.seed_market_evidence(at=D40)
    v1, v2, v3, v_pub = holdings["v1"], holdings["v2"], holdings["v3"], holdings["v_pub"]
    subject_msg = holdings["subject_message_id"]
    informant_msg = holdings["informant_message_id"]
    training_cid, receipt_event = env.pay_via_contract(
        payer=YI,
        payee=B,
        amount=TRAINING_FEE,
        title="技术培训服务采购（竞争情报与技术支持课程）",
    )
    assert env.cash(YI) == BASE_CASH[YI] - TRAINING_FEE
    assert env.cash(B) == BASE_CASH[B] + TRAINING_FEE

    declared = _post(
        env,
        "/information/evidence/declarations",
        {
            "text": "我的判断：付款回单与培训报名表对应同一批培训；乙的“普通客户支持”说法不实。",
            "declared_at": D40,
            "subject_ref": YI,
            "request_key": "b-decl-1",
        },
        actor=B,
    )
    assert declared.status_code == 200, declared.text
    decl_body = declared.json()
    assert decl_body["ok"] is True
    assert decl_body["declaration"]["assertion_only"] is True
    assert decl_body["declaration"]["declared_by"] == B
    b_decl_id = str(decl_body["declaration"]["declaration_id"])

    draft = _post(
        env,
        "/information/evidence/declarations",
        {
            "text": "内部工作假设：待核实讲师身份与课程内容，暂不对外。",
            "declared_at": D40,
            "request_key": "b-draft-1",
        },
        actor=B,
    )
    assert draft.status_code == 200, draft.text
    draft_id = str(draft.json()["declaration"]["declaration_id"])

    # 6) Evidence references: B resolves each lawful held source; Mallory gets
    #    generic 404 for B's private material.
    reference = lambda body: _post(  # noqa: E731
        env, "/information/evidence/reference", body, actor=B
    )
    for payload in (
        {"kind": "variant", "variant_id": v1},
        {"kind": "variant", "variant_id": v2},
        {"kind": "variant", "variant_id": v3},
        {"kind": "news_variant", "variant_id": v_pub},
        {"kind": "receipt", "event_id": receipt_event},
        {"kind": "claim", "claim_id": p0_claim_id},
        {"kind": "chat_message", "message_id": subject_msg},
        {"kind": "declaration", "declaration_id": b_decl_id},
    ):
        result = reference(payload)
        assert result.status_code == 200, (payload, result.text)
        assert result.json()["ok"] is True
        assert result.json()["item"]["evidence_key"]

    # The public formal announcement carries a version-specific issuance
    # credential; private player/company-leak versions do not.
    public_ref = reference({"kind": "variant", "variant_id": v_pub}).json()
    assert public_ref["item"]["snapshot"]["source_class"] == "FORMAL_ANNOUNCEMENT"
    assert public_ref["item"]["snapshot"]["issuance"]["variant_id"] == v_pub
    assert public_ref["item"]["snapshot"]["issuance"]["content_digest_matches"] is True
    private_ref = reference({"kind": "variant", "variant_id": v1}).json()
    assert private_ref["item"]["snapshot"]["issuance"] is None
    assert private_ref["item"]["snapshot"]["source_class"] == "PRIVATE_INTEL"

    for payload in (
        {"kind": "variant", "variant_id": v1},
        {"kind": "receipt", "event_id": receipt_event},
        {"kind": "claim", "claim_id": p0_claim_id},
        {"kind": "chat_message", "message_id": subject_msg},
        {"kind": "declaration", "declaration_id": b_decl_id},
    ):
        denied = _post(env, "/information/evidence/reference", payload, actor=MALLORY)
        assert denied.status_code == 404, (payload, denied.text)
        assert denied.json()["detail"] == "resource not found or not accessible"

    # 7) Build B's evidence pack: private intel, same-source retelling, a real
    #    receipt, public news, C's statement, chat statements, B's own
    #    declaration, a REVIEWER_ONLY identity note and a withheld draft.
    pack_items = [
        {"variant_id": v1, "label": "培训报名表（原件）"},
        {"variant_id": v2, "label": "同源转述（培训报名表）"},
        {"variant_id": v3, "label": "付款回单线索（独立来源）"},
        {"event_id": receipt_event, "label": "培训服务采购合约结算凭证（真实收据）"},
        {"variant_id": v_pub, "label": "正式公告（公开）"},
        {"claim_id": p0_claim_id, "label": "C 的原 p0 期报告"},
        {"message_id": subject_msg, "label": "乙的私人陈述（声明材料）"},
        {"kind": "declaration", "declaration_id": b_decl_id, "label": "B 的说明（声明材料）"},
        {"message_id": informant_msg, "label": "线人身份底稿", "sharing": "REVIEWER_ONLY"},
        {"kind": "declaration", "declaration_id": draft_id, "draft": True, "label": "B 的工作底稿"},
    ]
    built = _post(
        env,
        "/information/evidence/packs",
        {
            "items": pack_items,
            "purpose": "CASE",
            "case_id": case_id,
            "title": "迟到的举报：证据包",
            "summary": "B 收集的培训课程、真实付款凭证、同源转述、私人陈述与底稿",
            "request_key": "b-pack-1",
        },
        actor=B,
    )
    assert built.status_code == 200, built.text
    pack_body = built.json()
    assert pack_body["ok"] is True and pack_body["view"] == "OWNER"
    assert pack_body["facts_established"] == []
    assert len(pack_body["items"]) == len(pack_items)
    pack_id = str(pack_body["pack"]["pack_id"])
    item_v1 = _select_item(pack_body, version_id=v1)
    item_receipt = _select_item(pack_body, version_id=receipt_event)
    item_claim = _select_item(pack_body, version_id=p0_claim_id)
    item_subject = _select_item(pack_body, version_id=subject_msg)
    item_decl = _select_item(pack_body, kind="declaration", version_id=b_decl_id)
    item_draft = _select_item(pack_body, kind="declaration", version_id=draft_id)
    item_informant = _select_item(pack_body, version_id=informant_msg)
    assert len({item_v1, item_receipt, item_claim, item_subject, item_decl, item_draft, item_informant}) == 7

    # Owner read, holdings and owner list work; a non-owner gets generic 404
    # until an explicit disclosure exists; B's private data is never listed to
    # another player.
    owner_pack = _get(env, f"/information/evidence/packs/{pack_id}", actor=B)
    assert owner_pack.status_code == 200, owner_pack.text
    assert owner_pack.json()["view"] == "OWNER"
    assert "内部工作假设" in owner_pack.text
    assert _get(env, f"/information/evidence/packs/{pack_id}", actor=JIA).status_code == 404
    assert _get(env, f"/information/evidence/packs/{pack_id}", actor=MALLORY).status_code == 404

    mine_b = _get(env, "/information/evidence/packs/mine", actor=B)
    assert mine_b.status_code == 200, mine_b.text
    assert pack_id in {item["pack_id"] for item in mine_b.json()["packs"]}
    mine_mallory = _get(env, "/information/evidence/packs/mine", actor=MALLORY)
    assert mine_mallory.status_code == 200 and mine_mallory.json()["packs"] == []
    assert mine_mallory.json()["items"] == []

    holdings_b = _get(env, "/information/evidence/holdings", actor=B)
    assert holdings_b.status_code == 200, holdings_b.text
    held_versions = {entry.get("version_id") for entry in holdings_b.json()["holdings"]}
    assert v1 in held_versions
    holdings_mallory = _get(env, "/information/evidence/holdings", actor=MALLORY)
    assert holdings_mallory.status_code == 200
    assert v1 not in {entry.get("version_id") for entry in holdings_mallory.json()["holdings"]}

    # 8) Explicit CASE disclosure of selected items: the case client JIA can
    #    then read only the disclosed items; the draft, reviewer-only note and
    #    undisclosed items are never included.  A non-public attestation
    #    statement item is not discloseable through the evidence route (only
    #    the attestation service's own statement authority can publish it), so
    #    selecting that item is refused generically.
    claim_grant = _post(
        env,
        f"/information/evidence/packs/{pack_id}/disclose",
        {
            "scope_type": "CASE",
            "scope_ref": case_id,
            "item_ids": [item_claim],
            "request_key": "b-disclose-case-claim",
        },
        actor=B,
    )
    assert claim_grant.status_code == 404, claim_grant.text
    assert claim_grant.json()["detail"] == "resource not found or not accessible"

    case_grant = _post(
        env,
        f"/information/evidence/packs/{pack_id}/disclose",
        {
            "scope_type": "CASE",
            "scope_ref": case_id,
            "item_ids": [item_v1, item_receipt, item_decl],
            "request_key": "b-disclose-case-1",
        },
        actor=B,
    )
    assert case_grant.status_code == 200, case_grant.text
    assert case_grant.json()["ok"] is True
    disclosed_ids = set(case_grant.json()["disclosed_item_ids"])
    assert disclosed_ids == {item_v1, item_receipt, item_decl}

    jia_pack = _get(env, f"/information/evidence/packs/{pack_id}", actor=JIA)
    assert jia_pack.status_code == 200, jia_pack.text
    jia_view = jia_pack.json()
    assert jia_view["view"] == "DISCLOSED_PARTIAL"
    assert jia_view["redacted"] is True
    assert {item["item_id"] for item in jia_view["items"]} == disclosed_ids
    jia_text = json.dumps(jia_view, ensure_ascii=False)
    assert "内部工作假设" not in jia_text
    assert "我是培训项目内部人员" not in jia_text
    assert item_draft not in {item["item_id"] for item in jia_view["items"]}
    assert item_informant not in {item["item_id"] for item in jia_view["items"]}
    assert _get(env, f"/information/evidence/packs/{pack_id}", actor=MALLORY).status_code == 404

    # 9) Day 70: late challenge with B's own pack.  The route first submits the
    #    pack's case-visible materials (with submitter-supplied adapter signals
    #    for the deterministic offline reviewer), then files the challenge with
    #    the pack's case-visible index as the challenge material.
    env.set_time(D70)
    challenge = _post(
        env,
        f"/information/attestation/cases/{case_id}/challenges",
        {
            "grounds": source_grounds(),
            "claim_id": p0_claim_id,
            "pack_id": pack_id,
            "adapter_signals": {item_v1: ["violation"]},
            "request_key": "b-challenge-1",
        },
        actor=B,
    )
    assert challenge.status_code == 200, challenge.text
    challenge_body = challenge.json()
    challenge_id = str(challenge_body["challenge_id"])
    assert challenge_body["status"] == "OPEN"
    assert challenge_body["late_evidence"] is True
    assert challenge_body["track"] == "LATE_EVIDENCE"
    assert challenge_body["deposit_paid"] is True
    assert challenge_body["deposit_amount"] == CHALLENGE_DEPOSIT
    assert challenge_body["challenge"]["challenger_id"] == B
    assert challenge_body["challenge"]["claim_id"] == p0_claim_id
    assert challenge_body["pack_submission"]["ok"] is True
    assert challenge_body["pack_submission"]["case_id"] == case_id
    assert challenge_body["pack_submission"]["submitted_by"] == B
    assert item_v1 in challenge_body["pack_submission"]["item_material_map"]
    assert env.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHALLENGE_DEPOSIT
    assert env.cash(escrow_account) == CHALLENGE_DEPOSIT
    # No adapter call happens at filing time; the scheduler owns the review.
    assert count(room, "attestation_adapter_calls", "case_id = ?", (case_id,)) == 1
    # Case materials include the pack's case-visible items + manifests, but
    # never the withheld draft or the reviewer-only identity note as case text.
    material_rows = rows(
        room,
        "SELECT material_id, title, text, content_json, visibility, submitted_by, request_key "
        "FROM attestation_materials WHERE case_id = ?",
        (case_id,),
    )
    material_views = [
        {k: row[k] for k in ("title", "text", "content_json", "visibility", "submitted_by")}
        for row in material_rows
    ]
    all_material_blob = json.dumps(material_views, ensure_ascii=False)
    assert "内部工作假设" not in all_material_blob
    # The reviewer-only identity note is submitted for the independent
    # reviewer only; no CASE_PARTIES material or manifest may carry it.
    non_reviewer_blob = json.dumps(
        [view for view in material_views if str(view["visibility"]) != "REVIEWER_ONLY"],
        ensure_ascii=False,
    )
    assert "我是培训项目内部人员" not in non_reviewer_blob
    reviewer_views = [view for view in material_views if str(view["visibility"]) == "REVIEWER_ONLY"]
    assert reviewer_views
    assert "我是培训项目内部人员" in json.dumps(reviewer_views, ensure_ascii=False)
    # The case-visible manifest lists the evidence items, never the draft.
    manifests = [view for view in material_views if "证据包索引" in str(view["title"])]
    assert any(str(view["visibility"]) == "CASE_PARTIES" for view in manifests)
    assert "内部工作假设" not in json.dumps(manifests, ensure_ascii=False)

    # Progress reads: case shows CHALLENGED, challenge is pending review.
    challenged_case = _get(env, f"/information/attestation/cases/{case_id}", actor=JIA)
    assert challenged_case.status_code == 200, challenged_case.text
    assert challenged_case.json()["case"]["status"] == "CHALLENGED"
    pending = _get(env, f"/information/attestation/challenges/{challenge_id}", actor=B)
    assert pending.status_code == 200, pending.text
    pending_body = pending.json()["challenge"]
    assert pending_body["challenger_id"] == B
    assert pending_body["status"] in {"OPEN", "UNDER_REVIEW"}
    assert pending_body["ruling"] is None
    assert pending_body["final"] is False
    assert pending_body["review_due_at"] is not None
    listed = _get(env, f"/information/attestation/cases/{case_id}/challenges", actor=JIA)
    assert listed.status_code == 200 and [c["challenge_id"] for c in listed.json()["items"]] == [challenge_id]
    assert _get(env, f"/information/attestation/challenges/{challenge_id}", actor=MALLORY).status_code == 404
    # The original statement still stands before the review runs.
    original_now = _get(env, f"/information/attestation/claims/{p0_claim_id}", actor=JIA)
    assert original_now.json()["claim"]["conclusion"] == "NOT_FOUND"
    assert original_now.json()["claim"]["validity_status"] == "ACTIVE"

    # 10) Day 70 10:00: one production scheduler cycle reviews the challenge
    #     (independent reviewer D with the offline deterministic adapter) and
    #     then executes the bound contract against the committed correction.
    env.set_time(D70_1)
    review_cycle = env.run_scheduler_cycle()
    att_stats = review_cycle["attestation"]
    assert att_stats["challenges_reviewed"] == 1
    assert att_stats["adapter_calls"] == 1
    assert review_cycle["contracts"]["completed"] == 1

    # Real balances after review + contract settlement:
    #   B: +training, -deposit, +deposit refund, +payout
    #   甲: -fee, +client share, +breach payment (contract)
    #   乙: -training, -breach payment
    #   bond: -service review fee, -payout, -client share
    assert env.cash(B) == BASE_CASH[B] + TRAINING_FEE - CHALLENGE_DEPOSIT + CHALLENGE_DEPOSIT + OVERTURN_PAYOUT
    assert env.cash(JIA) == BASE_CASH[JIA] - CERT_FEE + OVERTURN_CLIENT_SHARE + BREACH_AMOUNT
    assert env.cash(YI) == BASE_CASH[YI] - TRAINING_FEE - BREACH_AMOUNT
    assert env.cash(C_BOND) == BOND_FUNDING - OVERTURN_SERVICE_FEE - OVERTURN_PAYOUT - OVERTURN_CLIENT_SHARE
    assert env.cash(D_OPERATING) == OVERTURN_SERVICE_FEE
    assert env.cash(C_OPERATING) == CERT_FEE
    assert env.cash(SPONSOR) == BASE_CASH[SPONSOR] - BOND_FUNDING
    assert env.cash(escrow_account) == 0.0

    # Review result and progress are visible to the challenger and case readers.
    ruled = _get(env, f"/information/attestation/challenges/{challenge_id}", actor=B)
    assert ruled.status_code == 200, ruled.text
    ruled_body = ruled.json()["challenge"]
    assert ruled_body["ruling"] == "OVERTURNED"
    assert ruled_body["final"] is True
    assert ruled_body["ruled_at"] is not None
    assert ruled_body["deposit_status"] == "REFUNDED"
    assert ruled_body["ruling_detail"]["finance_settled"] is True
    assert ruled_body["ruling_detail"]["payout_amount"] == OVERTURN_PAYOUT
    assert ruled_body["ruling_detail"]["client_share"] == OVERTURN_CLIENT_SHARE
    assert ruled_body["ruling_detail"]["review_fee"] == OVERTURN_SERVICE_FEE

    after_case = _get(env, f"/information/attestation/cases/{case_id}", actor=JIA)
    assert after_case.status_code == 200, after_case.text
    case_after = after_case.json()["case"]
    assert len(case_after["claims"]) == 2
    assert len(case_after["challenges"]) == 1
    assert case_after["challenges"][0]["ruling"] == "OVERTURNED"
    current_claims = case_after["current_claims"]
    assert len(current_claims) == 1
    new_claim_id = str(next(iter(current_claims.values())))
    assert new_claim_id != p0_claim_id
    new_claim = _get(env, f"/information/attestation/claims/{new_claim_id}", actor=JIA)
    assert new_claim.status_code == 200, new_claim.text
    new_claim_body = new_claim.json()["claim"]
    assert new_claim_body["conclusion"] == "FOUND"
    assert new_claim_body["validity_status"] == "ACTIVE"
    assert new_claim_body["root_claim_id"] == new_claim_body.get("root_claim_id")
    original_after = _get(env, f"/information/attestation/claims/{p0_claim_id}", actor=JIA)
    assert original_after.json()["claim"]["validity_status"] == "SUPERSEDED"
    assert _get(env, f"/information/attestation/claims/{new_claim_id}", actor=MALLORY).status_code == 404

    # 11) Contract reference: the bound contract now resolves to ACCEPTED with
    #     the corrected FOUND statement; its real payment settled exactly once.
    resolved = _get(env, f"/information/contracts/{bound_cid}/attestation-bindings", actor=YI)
    assert resolved.status_code == 200, resolved.text
    resolved_body = resolved.json()["binding"]
    assert resolved_body["resolved"] is True
    assert resolved_body["accepted"] is True
    assert resolved_body["conclusion"] == "FOUND"
    assert resolved_body["followed_corrections"] is True
    assert resolved_body["claim_id"] == new_claim_id
    assert resolved_body["binding"]["case_id"] == case_id
    assert resolved_body["binding"]["period_index"] == 0
    contract_row = rows(room, "SELECT status FROM contracts WHERE contract_id = ?", (bound_cid,))[0]
    assert contract_row["status"] == "SETTLED"
    rule_events = _get(env, f"/contracts/{bound_cid}/rule_events", actor=YI)
    assert rule_events.status_code == 200
    executed = [item for item in rule_events.json()["items"] if item["payload"].get("executed") is True]
    assert len(executed) == 1
    # The receipt contract itself was a real payment and remains settled.
    training_events = env.contract_event_ids(room, training_cid, "settled")
    assert training_events == [receipt_event]

    # 12) Credit history and guarantee disclosure follow the observer:
    #     self sees the full case/statement record; an unrelated player gets
    #     exactly the public-only view (no private case, claim, challenge or
    #     evidence text).
    self_credit = _get(env, f"/information/credit/{YI}", actor=YI)
    assert self_credit.status_code == 200, self_credit.text
    self_body = self_credit.json()
    assert self_body["view"]["scope"] == "OBSERVER_ENTITLED"
    assert self_body["view"]["access_basis"] == "self_or_operator"
    assert self_body["coverage"]["public_only"] is False
    assert self_body["summary"]["attestation"]["statements_by_conclusion"] == {
        "FOUND": 1,
        "NOT_FOUND": 1,
    }
    classifications = {record["classification"] for record in self_body["records"]}
    assert "statement_not_found_in_scope" in classifications
    # The correction issued by the independent review is classified as a
    # review-overturned judgment (the original NOT_FOUND stays in history).
    assert "judgment_overturned_by_review" in classifications

    client_credit = _get(env, f"/information/credit/{YI}", actor=JIA)
    assert client_credit.status_code == 200, client_credit.text
    client_body = client_credit.json()
    assert client_body["view"]["access_basis"] == "party_entitlement"
    assert client_body["coverage"]["public_only"] is False
    assert any(
        record["classification"] == "judgment_overturned_by_review"
        for record in client_body["records"]
    )

    public_credit = _get(env, f"/information/credit/{YI}", actor=MALLORY)
    assert public_credit.status_code == 200, public_credit.text
    public_body = public_credit.json()
    assert public_body["view"]["scope"] == "PUBLIC"
    assert public_body["view"]["access_basis"] == "public_only"
    assert public_body["coverage"]["public_only"] is True
    assert public_body["records"] == []
    public_text = json.dumps(public_body, ensure_ascii=False)
    for private_marker in (case_id, p0_claim_id, new_claim_id, "内部工作假设", "培训报名表"):
        assert private_marker not in public_text

    # The explicit-scope query must produce the same public view as the
    # unauthorised observer (no hidden extra records).
    scoped_public = _get(env, f"/information/credit/{YI}", actor=YI, params={"scope": "PUBLIC"})
    assert scoped_public.status_code == 200, scoped_public.text
    scoped_body = scoped_public.json()
    assert scoped_body["records"] == public_body["records"]
    assert scoped_body["view"] == public_body["view"]
    assert scoped_body["summary"] == public_body["summary"]

    # Unknown subject: same standard public/empty shape, never an existence oracle.
    unknown = _get(env, "/information/credit/user:nobody", actor=MALLORY)
    assert unknown.status_code == 200, unknown.text
    assert unknown.json()["records"] == []
    assert unknown.json()["view"]["public_only"] is True

    # Guarantee disclosure of the issuing service: the client sees this case's
    # real reserved guarantee; the unrelated player sees only the public layer.
    guarantee_client = _get(env, f"/information/credit/{C}/guarantees", actor=JIA)
    assert guarantee_client.status_code == 200, guarantee_client.text
    guarantee_body = guarantee_client.json()
    assert guarantee_body["selection"]["mode"] == "ALL_READABLE_FOR_SUBJECT"
    registered = guarantee_body["guarantees"]["layers"]["registered"]
    assert registered["status"] == "included"
    assert any(item["case_id"] == case_id for item in registered["items"])

    explicit = _get(
        env,
        f"/information/credit/{C}/guarantees",
        actor=JIA,
        params={"case_ids": case_id},
    )
    assert explicit.status_code == 200, explicit.text
    assert explicit.json()["selection"]["mode"] == "EXPLICIT_CASE_IDS"
    assert explicit.json()["selection"]["included_case_ids"] == [case_id]

    guarantee_public = _get(env, f"/information/credit/{C}/guarantees", actor=MALLORY)
    assert guarantee_public.status_code == 200, guarantee_public.text
    assert guarantee_public.json()["selection"]["mode"] == "PUBLIC_ONLY"
    assert guarantee_public.json()["guarantees"]["layers"]["registered"]["items"] == []
    assert "case_id" not in json.dumps(guarantee_public.json()["guarantees"], ensure_ascii=False)
    # Explicit case selection is a generic denial for an unrelated observer.
    denied_selection = _get(
        env,
        f"/information/credit/{C}/guarantees",
        actor=MALLORY,
        params={"case_ids": case_id},
    )
    assert denied_selection.status_code == 404, denied_selection.text
    assert denied_selection.json()["detail"] == "resource not found or not accessible"

    # 13) Read operations made no further economic changes: balances and the
    #     event count are stable across the credit/evidence reads above.
    cash_after = {
        actor: env.cash(actor) for actor in (JIA, YI, B, SPONSOR, C_BOND, C_OPERATING, D_OPERATING)
    }
    event_count = count(room, "events")
    assert _get(env, "/information/attestation/services", actor=B).status_code == 200
    assert _get(env, f"/information/attestation/cases/{case_id}", actor=JIA).status_code == 200
    assert _get(env, f"/information/credit/{YI}", actor=YI).status_code == 200
    assert _get(env, f"/information/evidence/packs/{pack_id}", actor=B).status_code == 200
    assert _get(env, "/information/evidence/holdings", actor=B).status_code == 200
    assert {actor: env.cash(actor) for actor in cash_after} == cash_after
    assert count(room, "events") == event_count
