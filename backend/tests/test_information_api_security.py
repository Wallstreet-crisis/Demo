"""Security, permission and read-only boundaries of the information API.

Covers: strict token authentication and room binding; token-derived actor (no
body/query impersonation); admin/NPC boundary; player agency controller rules;
evidence hold/read/disclosure separation and redaction; observer-scoped credit
and guarantee disclosure; and read-only behaviour on initialized, schema-only
and legacy (missing-table) rooms.
"""

from __future__ import annotations

import json
from uuid import uuid4

from information_api_support import (
    B,
    BASE_CASH,
    C,
    C_BOND,
    D,
    D0,
    D40,
    JIA,
    MALLORY,
    SPONSOR,
    YI,
    attestation_variable,
    binding_for_case,
    count,
    info_env,  # noqa: F401 - pytest fixture
    room_scope,
    setup_monitoring_case,
    snapshot_state,
    table_names,
    zero_money_request,
)
from ifrontier.services.attestation_reference import binding_digest as reference_binding_digest

ACTOR_MISMATCH = "request actor does not match authenticated player"
GENERIC_NOT_FOUND = "resource not found or not accessible"


def _get(env, path: str, *, actor: str, room: str | None = None, params: dict | None = None):
    return env.client.get(path, headers=env.auth(actor, room=room), params=params)


def _post(env, path: str, body: dict, *, actor: str, room: str | None = None, headers: dict | None = None):
    all_headers = env.auth(actor, room=room)
    if headers:
        all_headers.update(headers)
    return env.client.post(path, headers=all_headers, json=body)


def _declare(env, *, actor: str, text: str, key: str, room: str | None = None, **extra):
    body = {"text": text, "request_key": key, **extra}
    return _post(env, "/information/evidence/declarations", body, actor=actor, room=room)


# ---------------------------------------------------------------------------
# 1. Authentication, admin boundary and room binding
# ---------------------------------------------------------------------------


def test_information_requires_player_token_and_is_room_bound(info_env, monkeypatch):
    env = info_env
    client = env.client
    room1, room2 = env.room1, env.room2
    body = {
        "service_id": C,
        "request": zero_money_request(),
        "request_key": "noauth-quote",
    }
    cases = [
        ("GET", "/information/attestation/services", None),
        ("GET", f"/information/attestation/cases/{uuid4()}", None),
        ("GET", "/information/credit/user:b", None),
        ("GET", "/information/evidence/packs/mine", None),
        ("GET", "/information/evidence/holdings", None),
        ("GET", f"/information/contracts/{uuid4()}/attestation-bindings", None),
        ("POST", "/information/attestation/requests", body),
        ("POST", "/information/attestation/services", {"display_name": "x", "request_key": "noauth-reg"}),
        ("POST", "/information/evidence/declarations", {"text": "x", "request_key": "noauth-decl"}),
    ]
    for method, path, payload in cases:
        response = client.request(method, path, headers={"X-Room-Id": room1}, json=payload)
        assert response.status_code == 401, (path, response.text)
        assert response.json()["detail"] == "valid player token required"

    # Tampered / foreign-secret / malformed tokens are all invalid.
    token = env.claim(B)
    body_part, sig_part = token.split(".", 1)
    for bad in ("", "not-a-token", "a.b", token + "x", f"{body_part}A.{sig_part}", f"{body_part}.{sig_part}x"):
        headers = {"X-Room-Id": room1, "X-Player-Token": bad}
        assert client.get("/information/attestation/services", headers=headers).status_code == 401
        assert client.get("/information/credit/user:b", headers=headers).status_code == 401
        assert (
            client.post(
                "/information/evidence/declarations",
                headers=headers,
                json={"text": "x", "request_key": "bad-token"},
            ).status_code
            == 401
        )

    # An admin token is not a player identity: /information still requires the
    # player token, while the admin-only clock route keeps working as before.
    monkeypatch.setenv("IF_ADMIN_TOKEN", "admin-secret-information")
    admin = {"X-Room-Id": room1, "X-Admin-Token": "admin-secret-information"}
    for method, path, payload in cases[:4]:
        response = client.request(method, path, headers=admin, json=payload)
        assert response.status_code == 401, (path, response.text)
    assert client.get("/admin/clock", headers=admin).status_code == 200
    # admin + player token acts only as the player
    both = {**admin, **env.auth(B)}
    assert client.get("/information/attestation/services", headers=both).status_code == 200

    # Tokens are bound to the room: cross-room presentation is 401 in both directions.
    b_room1 = env.auth(B, room=room1)
    b_room2 = env.auth(B, room=room2)
    for headers in ({**b_room1, "X-Room-Id": room2}, {**b_room2, "X-Room-Id": room1}):
        assert client.get("/information/attestation/services", headers=headers).status_code == 401
        assert client.get("/information/credit/user:b", headers=headers).status_code == 401
        assert (
            client.post(
                "/information/evidence/declarations",
                headers=headers,
                json={"text": "x", "request_key": "cross-room"},
            ).status_code
            == 401
        )

    # A valid token for room2 cannot read a room1 object by id (404, not 401).
    _, case_id = setup_monitoring_case(env)
    cross_object = client.get(
        f"/information/attestation/cases/{case_id}", headers=env.auth(B, room=room2)
    )
    assert cross_object.status_code == 404, cross_object.text
    assert cross_object.json()["detail"] == GENERIC_NOT_FOUND
    # The same id is readable in its own room by a case reader.
    assert client.get(f"/information/attestation/cases/{case_id}", headers=env.auth(JIA)).status_code == 200

    # Reserved service/system identities cannot be claimed as players.
    for reserved in (C, D, "system", "system:tick", "bot:inst:1", "gm:root"):
        claim = client.post("/auth/claim", json={"actor_id": reserved}, headers={"X-Room-Id": room1})
        assert claim.status_code in {403, 404}, (reserved, claim.text)


# ---------------------------------------------------------------------------
# 2. Token-derived actor, forgery rejection and the default NPC boundary
# ---------------------------------------------------------------------------


def test_actor_is_derived_from_token_forgery_is_403_and_npc_cannot_be_operated(info_env, monkeypatch):
    env = info_env
    room = env.room1
    client = env.client
    env.claim(B)
    env.claim(JIA)
    env.claim(MALLORY)
    base = {
        "services": count(room, "attestation_services"),
        "quotes": count(room, "attestation_quotes"),
        "cases": count(room, "attestation_cases"),
        "declarations": count(room, "news_evidence_declarations"),
        "packs": count(room, "news_evidence_packs"),
        "events": count(room, "events"),
    }
    quote_request = zero_money_request()
    forged_posts = [
        (
            "/information/attestation/requests",
            {"actor_id": JIA, "service_id": C, "request": quote_request, "request_key": "forge-q1"},
        ),
        (
            "/information/attestation/requests",
            {"client_id": JIA, "service_id": C, "request": quote_request, "request_key": "forge-q2"},
        ),
        (
            "/information/attestation/services",
            {"operator_id": JIA, "display_name": "x", "request_key": "forge-s1"},
        ),
        (
            "/information/attestation/services",
            {"controller_id": JIA, "display_name": "x", "request_key": "forge-s2"},
        ),
        (
            "/information/attestation/services",
            {"actor_id": JIA, "display_name": "x", "request_key": "forge-s3"},
        ),
        (
            "/information/evidence/declarations",
            {"text": "x", "declared_by": JIA, "request_key": "forge-d1"},
        ),
        (
            "/information/evidence/declarations",
            {"text": "x", "actor_id": JIA, "request_key": "forge-d2"},
        ),
        (
            "/information/evidence/packs",
            {"items": [{"kind": "declaration", "declaration_id": "x"}], "owner_id": JIA, "request_key": "forge-p1"},
        ),
        (
            "/information/evidence/reference",
            {"kind": "declaration", "declaration_id": "x", "actor_id": JIA, "request_key": "forge-r1"},
        ),
        (
            f"/information/attestation/cases/{uuid4()}/challenges",
            {"grounds": "x", "challenger_id": JIA, "request_key": "forge-c1"},
        ),
        (
            f"/information/attestation/cases/{uuid4()}/challenges",
            {"grounds": "x", "actor_id": JIA, "request_key": "forge-c2"},
        ),
    ]
    for path, payload in forged_posts:
        response = _post(env, path, payload, actor=B)
        assert response.status_code == 403, (path, response.text)
        assert response.json()["detail"] == ACTOR_MISMATCH

    forged_gets = [
        ("/information/attestation/services", {"actor_id": JIA}),
        ("/information/attestation/services", {"client_id": JIA}),
        ("/information/credit/user:b", {"observer_id": JIA}),
        ("/information/evidence/holdings", {"owner_id": JIA}),
        ("/information/evidence/packs/mine", {"operator_id": JIA}),
        ("/information/evidence/packs/mine", {"actor_id": JIA}),
    ]
    for path, params in forged_gets:
        response = _get(env, path, actor=B, params=params)
        assert response.status_code == 403, (path, params, response.text)
        assert response.json()["detail"] == ACTOR_MISMATCH

    after_forgery = {
        "services": count(room, "attestation_services"),
        "quotes": count(room, "attestation_quotes"),
        "cases": count(room, "attestation_cases"),
        "declarations": count(room, "news_evidence_declarations"),
        "packs": count(room, "news_evidence_packs"),
        "events": count(room, "events"),
    }
    assert after_forgery == base

    # Self-identity fields are harmless: the token owner may repeat their own id.
    assert _get(env, "/information/attestation/services", actor=B, params={"actor_id": B, "client_id": B}).status_code == 200
    own_decl = _declare(
        env,
        actor=B,
        text="B 自己的声明（自报身份字段与令牌一致）",
        key="self-decl-1",
        actor_id=B,
        declared_by=B,
    )
    assert own_decl.status_code == 200, own_decl.text
    assert own_decl.json()["declaration"]["declared_by"] == B
    self_quote = _post(
        env,
        "/information/attestation/requests",
        {
            "actor_id": B,
            "client_id": B,
            "service_id": C,
            "request": quote_request,
            "request_key": "self-quote-1",
        },
        actor=B,
    )
    assert self_quote.status_code == 200, self_quote.text
    assert self_quote.json()["quote"]["client_id"] == B
    assert self_quote.json()["status"] == "OFFERED"

    # The default agency's offer is produced by server policy.  A player token
    # (even with the admin token attached) cannot operate the NPC: both the
    # client and an unrelated player get the same generic 404.
    monkeypatch.setenv("IF_ADMIN_TOKEN", "admin-secret-information")
    npc_quote = _post(
        env,
        "/information/attestation/requests",
        {"service_id": C, "request": quote_request, "request_key": "npc-quote-1"},
        actor=JIA,
    )
    assert npc_quote.status_code == 200, npc_quote.text
    npc_quote_id = npc_quote.json()["quote_id"]
    assert npc_quote.json()["auto_accepted"] is True
    for actor, extra in ((B, {"X-Admin-Token": "admin-secret-information"}), (MALLORY, None), (JIA, None)):
        try_respond = _post(
            env,
            f"/information/attestation/requests/{npc_quote_id}/respond",
            {"decision": "REJECT", "request_key": f"npc-respond-{actor}-{uuid4().hex[:6]}"},
            actor=actor,
            headers=extra,
        )
        assert try_respond.status_code == 404, (actor, try_respond.text)
        assert try_respond.json()["detail"] == GENERIC_NOT_FOUND
    # admin token without any player token cannot answer the NPC either
    admin_only = client.post(
        f"/information/attestation/requests/{npc_quote_id}/respond",
        headers={"X-Room-Id": room, "X-Admin-Token": "admin-secret-information"},
        json={"decision": "REJECT", "request_key": "npc-admin-only"},
    )
    assert admin_only.status_code == 401
    still_offered = _get(env, f"/information/attestation/quotes/{npc_quote_id}", actor=JIA)
    assert still_offered.status_code == 200
    assert still_offered.json()["quote"]["status"] == "OFFERED"

    # A player cannot register a registry:/system: service identity.
    for reserved in ("registry:evil", "system:evil"):
        bad = _post(
            env,
            "/information/attestation/services",
            {"service_id": reserved, "display_name": "evil", "request_key": f"reserved-{reserved}"},
            actor=B,
        )
        assert bad.status_code == 400, (reserved, bad.text)
    assert count(room, "attestation_services") == base["services"]

    # The client can still accept the server-produced default offer, creating
    # a real (zero-money) case; the auditor cannot read that private case.
    accepted = _post(
        env,
        f"/information/attestation/requests/{npc_quote_id}/accept",
        {"request_key": "npc-accept-1"},
        actor=JIA,
    )
    assert accepted.status_code == 200, accepted.text
    npc_case = accepted.json()["case_id"]
    assert _get(env, f"/information/attestation/cases/{npc_case}", actor=JIA).status_code == 200
    assert _get(env, f"/information/attestation/cases/{npc_case}", actor=B).status_code == 404
    assert _get(env, f"/information/attestation/services/{C}", actor=B).status_code == 200
    assert _get(env, f"/information/attestation/services/{uuid4()}", actor=B).status_code == 404


# ---------------------------------------------------------------------------
# 3. Player agency registration and controller-only offer handling
# ---------------------------------------------------------------------------


def test_player_agency_registration_and_controller_only_respond(info_env):
    env = info_env
    client = env.client
    room = env.room1
    env.claim(JIA)
    env.claim(MALLORY)
    services_before = count(room, "attestation_services")
    events_before = count(room, "events")

    registration = {
        "service_id": "agency:b",
        "display_name": "B 的核验社",
        "pricing": {"one_time_fee": 0.0, "currency": "CASH"},
        "capabilities": ["PERIODIC", "EXCEPTION", "NO_OBJECTION"],
        "domains": ["trade", "training"],
        "liability_limit": 0.0,
        "terms": {"role": "ISSUER", "note": "player-run agency"},
        "metadata": {"operator": "b"},
        "request_key": "agency-reg-1",
    }
    registered = _post(env, "/information/attestation/services", registration, actor=B)
    assert registered.status_code == 200, registered.text
    reg_body = registered.json()
    assert reg_body["idempotent"] is False
    service = reg_body["service"]
    assert service["service_id"] == "agency:b"
    assert service["kind"] == "PLAYER"
    assert service["controller_id"] == B
    assert service["status"] == "ACTIVE"
    assert service["bond"] is not None
    assert count(room, "attestation_services") == services_before + 1
    assert count(room, "events") == events_before + 1
    # The agency's accounts start at zero; no real money was minted.
    assert env.cash("agency:b:bond") == 0.0
    assert env.cash("agency:b:operating") == 0.0

    # Same key + same payload replays the first response without a second service.
    replay = _post(env, "/information/attestation/services", registration, actor=B)
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json() == reg_body
    assert count(room, "attestation_services") == services_before + 1
    assert count(room, "events") == events_before + 1

    # Same service_id by the same operator under a new key is service-idempotent.
    again = _post(
        env,
        "/information/attestation/services",
        {**registration, "display_name": "ignored-on-replay", "request_key": "agency-reg-2"},
        actor=B,
    )
    assert again.status_code == 200, again.text
    assert again.json()["idempotent"] is True
    assert again.json()["service"]["display_name"] == "B 的核验社"
    assert count(room, "attestation_services") == services_before + 1
    assert count(room, "events") == events_before + 1

    # Another operator cannot take the same service id.
    stolen = _post(
        env,
        "/information/attestation/services",
        {**registration, "request_key": "agency-steal-1"},
        actor=MALLORY,
    )
    assert stolen.status_code == 409, stolen.text
    assert count(room, "attestation_services") == services_before + 1

    # Custom service accounts / adapters are refused before any write.
    for field, value in (
        ("bond_account", C_BOND),
        ("operating_account", C_BOND),
        ("adapter_id", "online:model"),
    ):
        bad = _post(
            env,
            "/information/attestation/services",
            {"service_id": f"agency:bad-{field}", field: value, "request_key": f"bad-{field}"},
            actor=B,
        )
        assert bad.status_code == 400, (field, bad.text)
        assert field in bad.json()["detail"]
    assert count(room, "attestation_services") == services_before + 1

    # Public service profile is readable by any authenticated player.
    profile = _get(env, "/information/attestation/services/agency:b", actor=MALLORY)
    assert profile.status_code == 200, profile.text
    assert profile.json()["service"]["controller_id"] == B
    assert profile.json()["service"]["kind"] == "PLAYER"

    # Client requests a quote from the player agency: it stays REQUESTED (no
    # automatic NPC policy for PLAYER services).
    requested = _post(
        env,
        "/information/attestation/requests",
        {
            "service_id": "agency:b",
            "request": zero_money_request(),
            "request_key": "player-quote-1",
        },
        actor=JIA,
    )
    assert requested.status_code == 200, requested.text
    qbody = requested.json()
    assert qbody["status"] == "REQUESTED"
    assert qbody["auto_accepted"] is False
    assert qbody["auto_accept"] is None
    quote_id = qbody["quote_id"]
    assert qbody["quote"]["client_id"] == JIA
    assert qbody["quote"]["service_id"] == "agency:b"

    # Quote reads: client and controller only; others get generic 404.
    assert _get(env, f"/information/attestation/quotes/{quote_id}", actor=JIA).status_code == 200
    assert _get(env, f"/information/attestation/quotes/{quote_id}", actor=B).status_code == 200
    assert _get(env, f"/information/attestation/quotes/{quote_id}", actor=MALLORY).status_code == 404

    # Only the service controller may respond.  Client and unrelated players get
    # the same generic 404; the quote remains REQUESTED.
    for actor in (JIA, MALLORY):
        denied = _post(
            env,
            f"/information/attestation/requests/{quote_id}/respond",
            {"decision": "ACCEPT", "request_key": f"bad-respond-{actor}"},
            actor=actor,
        )
        assert denied.status_code == 404, (actor, denied.text)
        assert denied.json()["detail"] == GENERIC_NOT_FOUND
    still_requested = _get(env, f"/information/attestation/quotes/{quote_id}", actor=B)
    assert still_requested.json()["quote"]["status"] == "REQUESTED"

    # Controller accepts -> OFFERED; a second ACCEPT under a new key is idempotent.
    offered = _post(
        env,
        f"/information/attestation/requests/{quote_id}/respond",
        {"decision": "ACCEPT", "note": "accepted by operator", "request_key": "b-respond-1"},
        actor=B,
    )
    assert offered.status_code == 200, offered.text
    assert offered.json()["status"] == "OFFERED"
    assert offered.json()["idempotent"] is False
    assert offered.json()["degraded"] is False
    events_after_offer = count(room, "events")
    offered_again = _post(
        env,
        f"/information/attestation/requests/{quote_id}/respond",
        {"decision": "ACCEPT", "note": "accepted by operator", "request_key": "b-respond-2"},
        actor=B,
    )
    assert offered_again.status_code == 200, offered_again.text
    assert offered_again.json()["idempotent"] is True
    assert offered_again.json()["status"] == "OFFERED"
    assert count(room, "events") == events_after_offer

    # Client accepts the offer: real case opened; controller can read it.
    accepted = _post(
        env,
        f"/information/attestation/requests/{quote_id}/accept",
        {"request_key": "player-accept-1"},
        actor=JIA,
    )
    assert accepted.status_code == 200, accepted.text
    case_id = accepted.json()["case_id"]
    assert accepted.json()["case"]["service_id"] == "agency:b"
    assert accepted.json()["case"]["client_id"] == JIA
    assert env.cash(JIA) == BASE_CASH[JIA]  # zero-money case: no fee charged
    assert _get(env, f"/information/attestation/cases/{case_id}", actor=JIA).status_code == 200
    assert _get(env, f"/information/attestation/cases/{case_id}", actor=B).status_code == 200
    assert _get(env, f"/information/attestation/cases/{case_id}", actor=MALLORY).status_code == 404
    assert _get(env, f"/information/attestation/cases/{case_id}/claims", actor=B).status_code == 200

    # The controller cannot flip an already accepted quote with a new key.
    late_reject = _post(
        env,
        f"/information/attestation/requests/{quote_id}/respond",
        {"decision": "REJECT", "request_key": "b-respond-late"},
        actor=B,
    )
    assert late_reject.status_code == 409, late_reject.text


# ---------------------------------------------------------------------------
# 4. Evidence hold / read / disclosure separation and redaction
# ---------------------------------------------------------------------------


def test_evidence_pack_hold_read_disclose_permissions_and_redaction(info_env):
    env = info_env
    room = env.room1
    env.claim(MALLORY)
    _, case_id = setup_monitoring_case(env)
    env.set_time(D40)
    holdings = env.seed_market_evidence(at=D40)
    v1, v2, v_pub = holdings["v1"], holdings["v2"], holdings["v_pub"]
    subject_msg = holdings["subject_message_id"]
    informant_msg = holdings["informant_message_id"]
    _training_cid, receipt_event = env.pay_via_contract(
        payer=YI, payee=B, amount=10_000.0, title="培训服务采购（真实收据）"
    )

    decl = _declare(env, actor=B, text="B 的说明：两份材料指向同一批培训。", key="ev-decl-1", declared_at=D40)
    assert decl.status_code == 200, decl.text
    b_decl_id = decl.json()["declaration"]["declaration_id"]
    draft = _declare(env, actor=B, text="内部工作假设：待核实讲师身份，暂不对外。", key="ev-draft-1", declared_at=D40)
    assert draft.status_code == 200, draft.text
    draft_id = draft.json()["declaration"]["declaration_id"]
    pack_count_before = count(room, "news_evidence_packs")

    # 1) Holding alone never grants another player reference access.
    for payload in (
        {"kind": "variant", "variant_id": v1},
        {"kind": "receipt", "event_id": receipt_event},
        {"kind": "chat_message", "message_id": subject_msg},
        {"kind": "declaration", "declaration_id": b_decl_id},
    ):
        denied = _post(env, "/information/evidence/reference", payload, actor=MALLORY)
        assert denied.status_code == 404, (payload, denied.text)
        assert denied.json()["detail"] == GENERIC_NOT_FOUND
    # And an unreadable item cannot be laundered into a pack.
    launder = _post(
        env,
        "/information/evidence/packs",
        {"items": [{"variant_id": v1}], "purpose": "CASE", "request_key": "launder-1"},
        actor=MALLORY,
    )
    assert launder.status_code == 404, launder.text
    assert count(room, "news_evidence_packs") == pack_count_before
    # An empty pack is a client error, not an empty success.
    empty = _post(
        env,
        "/information/evidence/packs",
        {"items": [], "purpose": "CASE", "request_key": "empty-pack-1"},
        actor=B,
    )
    assert empty.status_code == 400, empty.text
    assert count(room, "news_evidence_packs") == pack_count_before

    # 2) B builds the pack from lawful holdings.
    pack_items = [
        {"variant_id": v1, "label": "培训报名表（原件）"},
        {"variant_id": v2, "label": "同源转述"},
        {"event_id": receipt_event, "label": "真实收据"},
        {"variant_id": v_pub, "label": "正式公告（公开）"},
        {"message_id": subject_msg, "label": "乙的私人陈述"},
        {"kind": "declaration", "declaration_id": b_decl_id, "label": "B 的说明"},
        {"message_id": informant_msg, "label": "线人身份底稿", "sharing": "REVIEWER_ONLY"},
        {"kind": "declaration", "declaration_id": draft_id, "draft": True, "label": "B 的工作底稿"},
    ]
    built = _post(
        env,
        "/information/evidence/packs",
        {"items": pack_items, "purpose": "CASE", "case_id": case_id, "title": "证据包", "request_key": "ev-pack-1"},
        actor=B,
    )
    assert built.status_code == 200, built.text
    pack = built.json()
    pack_id = pack["pack"]["pack_id"]

    def item_for(*, version_id=None, kind=None):
        for item in pack["items"]:
            if version_id is not None and item.get("version_id") != version_id:
                continue
            if kind is not None and item.get("kind") != kind:
                continue
            return item["item_id"]
        raise AssertionError((version_id, kind))

    item_v1 = item_for(version_id=v1)
    item_receipt = item_for(version_id=receipt_event)
    item_subject = item_for(version_id=subject_msg)
    item_decl = item_for(kind="declaration", version_id=b_decl_id)
    item_draft = item_for(kind="declaration", version_id=draft_id)
    item_informant = item_for(version_id=informant_msg)

    # Owner sees everything; others see nothing until an explicit grant.
    owner = _get(env, f"/information/evidence/packs/{pack_id}", actor=B)
    assert owner.status_code == 200, owner.text
    assert owner.json()["view"] == "OWNER"
    assert "内部工作假设" in owner.text and "我是培训项目内部人员" in owner.text
    trace = _get(env, f"/information/evidence/packs/{pack_id}", actor=B, params={"include_source_status": "true"})
    assert trace.status_code == 200, trace.text
    trace_body = trace.json()
    assert trace_body["view"] == "TRACE"
    assert trace_body["facts_established"] == []
    assert item_decl in trace_body["assertion_only_item_ids"]
    assert item_draft in trace_body["assertion_only_item_ids"]
    for actor in (JIA, MALLORY):
        hidden = _get(env, f"/information/evidence/packs/{pack_id}", actor=actor)
        assert hidden.status_code == 404, (actor, hidden.text)
        assert hidden.json()["detail"] == GENERIC_NOT_FOUND
    # Non-owners cannot submit or disclose a pack they do not own.
    for actor in (JIA, MALLORY):
        submit_denied = _post(
            env,
            f"/information/evidence/packs/{pack_id}/submit",
            {"case_id": case_id, "request_key": f"steal-submit-{actor}"},
            actor=actor,
        )
        assert submit_denied.status_code == 404, (actor, submit_denied.text)
        disclose_denied = _post(
            env,
            f"/information/evidence/packs/{pack_id}/disclose",
            {"scope_type": "PUBLIC", "item_ids": [item_v1], "request_key": f"steal-disclose-{actor}"},
            actor=actor,
        )
        assert disclose_denied.status_code == 404, (actor, disclose_denied.text)
    assert count(room, "news_evidence_disclosures") == 0
    assert count(room, "news_evidence_case_submissions") == 0
    # Owner list and holdings are owner-scoped; another player sees none of B's.
    mine = _get(env, "/information/evidence/packs/mine", actor=B)
    assert mine.status_code == 200 and pack_id in {p["pack_id"] for p in mine.json()["packs"]}
    assert _get(env, "/information/evidence/packs/mine", actor=MALLORY).json()["packs"] == []
    assert _get(env, "/information/evidence/packs/mine", actor=JIA).json()["packs"] == []
    assert v1 in {h.get("version_id") for h in _get(env, "/information/evidence/holdings", actor=B).json()["holdings"]}
    assert v1 not in {h.get("version_id") for h in _get(env, "/information/evidence/holdings", actor=MALLORY).json()["holdings"]}

    # 3) Validation of disclosure requests (400) and generic refusal of a
    #    public-disclosure attempt on an inbox copy B merely holds.
    for bad_body in (
        {"scope_type": "WORLD", "item_ids": [item_v1], "request_key": "bad-scope-1"},
        {"scope_type": "CASE", "item_ids": [item_v1], "request_key": "bad-case-ref"},
        {"scope_type": "READERS", "item_ids": [item_v1], "request_key": "bad-readers"},
    ):
        bad = _post(env, f"/information/evidence/packs/{pack_id}/disclose", bad_body, actor=B)
        assert bad.status_code == 400, (bad_body, bad.text)
    assert count(room, "news_evidence_disclosures") == 0
    not_public = _post(
        env,
        f"/information/evidence/packs/{pack_id}/disclose",
        {"scope_type": "PUBLIC", "item_ids": [item_v1], "request_key": "not-public-1"},
        actor=B,
    )
    assert not_public.status_code == 404, not_public.text
    assert not_public.json()["detail"] == GENERIC_NOT_FOUND
    assert count(room, "news_evidence_disclosures") == 0

    # 4) PUBLIC disclosure of B's own declaration: everyone can read a partial
    #    view containing only that item; drafts/other items never appear.
    public_grant = _post(
        env,
        f"/information/evidence/packs/{pack_id}/disclose",
        {"scope_type": "PUBLIC", "item_ids": [item_decl], "request_key": "public-decl-1"},
        actor=B,
    )
    assert public_grant.status_code == 200, public_grant.text
    assert public_grant.json()["disclosed_item_ids"] == [item_decl]
    for actor in (JIA, MALLORY):
        partial = _get(env, f"/information/evidence/packs/{pack_id}", actor=actor)
        assert partial.status_code == 200, (actor, partial.text)
        view = partial.json()
        assert view["view"] == "DISCLOSED_PARTIAL" and view["redacted"] is True
        assert {i["item_id"] for i in view["items"]} == {item_decl}
        text = json.dumps(view, ensure_ascii=False)
        for marker in ("内部工作假设", "我是培训项目内部人员", "培训报名表：", "真实收据"):
            assert marker not in text, (actor, marker)

    # 5) CASE grant: case readers see the selected case-visible items; an
    #    unrelated player still only sees the public item.  A non-public
    #    attestation claim item is not discloseable here (generic refusal).
    case_grant = _post(
        env,
        f"/information/evidence/packs/{pack_id}/disclose",
        {
            "scope_type": "CASE",
            "scope_ref": case_id,
            "item_ids": [item_v1, item_receipt, item_decl],
            "request_key": "case-grant-1",
        },
        actor=B,
    )
    assert case_grant.status_code == 200, case_grant.text
    jia_view = _get(env, f"/information/evidence/packs/{pack_id}", actor=JIA)
    assert jia_view.status_code == 200, jia_view.text
    assert {i["item_id"] for i in jia_view.json()["items"]} == {item_v1, item_receipt, item_decl}
    jia_text = json.dumps(jia_view.json(), ensure_ascii=False)
    assert "内部工作假设" not in jia_text and "我是培训项目内部人员" not in jia_text
    mallory_view = _get(env, f"/information/evidence/packs/{pack_id}", actor=MALLORY)
    assert {i["item_id"] for i in mallory_view.json()["items"]} == {item_decl}
    assert count(room, "news_evidence_disclosures") == 2

    # 6) READERS grant: a named reader sees the additional item without any
    #    case access; case-only items stay hidden from that reader.
    readers_grant = _post(
        env,
        f"/information/evidence/packs/{pack_id}/disclose",
        {"scope_type": "READERS", "item_ids": [item_receipt], "reader_ids": [MALLORY], "request_key": "readers-grant-1"},
        actor=B,
    )
    assert readers_grant.status_code == 200, readers_grant.text
    mallory_after = _get(env, f"/information/evidence/packs/{pack_id}", actor=MALLORY)
    assert {i["item_id"] for i in mallory_after.json()["items"]} == {item_decl, item_receipt}
    mallory_text = json.dumps(mallory_after.json(), ensure_ascii=False)
    assert "内部工作假设" not in mallory_text and "我是培训项目内部人员" not in mallory_text
    # JIA is not a named reader: READERS does not widen access.
    jia_after = _get(env, f"/information/evidence/packs/{pack_id}", actor=JIA)
    assert {i["item_id"] for i in jia_after.json()["items"]} == {item_v1, item_receipt, item_decl}
    assert item_informant not in {i["item_id"] for i in jia_after.json()["items"]}
    assert item_subject not in {i["item_id"] for i in jia_after.json()["items"]}
    # Disclosure does not turn the private source into a publicly referenceable one.
    still_hidden = _post(
        env, "/information/evidence/reference", {"kind": "receipt", "event_id": receipt_event}, actor=MALLORY
    )
    assert still_hidden.status_code == 404
    assert _post(env, "/information/evidence/reference", {"kind": "variant", "variant_id": v1}, actor=MALLORY).status_code == 404


# ---------------------------------------------------------------------------
# 5. Credit history / guarantee disclosure privacy and time controls
# ---------------------------------------------------------------------------


def test_credit_and_guarantee_disclosure_privacy_unknown_and_no_time_override(info_env):
    env = info_env
    room = env.room1
    env.claim(MALLORY)
    _, case_id = setup_monitoring_case(env)

    # Self / client / outsider views of the same subject differ by entitlement.
    self_credit = _get(env, f"/information/credit/{YI}", actor=YI)
    assert self_credit.status_code == 200, self_credit.text
    self_body = self_credit.json()
    assert self_body["view"]["access_basis"] == "self_or_operator"
    assert self_body["coverage"]["public_only"] is False
    assert self_body["records"]
    assert any(record["record_type"] == "certification_case" for record in self_body["records"])

    client_credit = _get(env, f"/information/credit/{YI}", actor=JIA)
    assert client_credit.status_code == 200, client_credit.text
    assert client_credit.json()["view"]["access_basis"] == "party_entitlement"
    assert client_credit.json()["coverage"]["public_only"] is False

    outsider = _get(env, f"/information/credit/{YI}", actor=MALLORY)
    assert outsider.status_code == 200, outsider.text
    outsider_body = outsider.json()
    assert outsider_body["view"]["scope"] == "PUBLIC"
    assert outsider_body["view"]["access_basis"] == "public_only"
    assert outsider_body["coverage"]["public_only"] is True
    assert outsider_body["records"] == []
    assert case_id not in json.dumps(outsider_body, ensure_ascii=False)
    # Explicit PUBLIC scope as an entitled player is the same public projection.
    scoped = _get(env, f"/information/credit/{YI}", actor=YI, params={"scope": "PUBLIC"})
    assert scoped.status_code == 200, scoped.text
    assert scoped.json()["records"] == outsider_body["records"]
    assert scoped.json()["view"] == outsider_body["view"]

    # Unknown subject: standard public/empty shape (no existence oracle).
    ghost = _get(env, "/information/credit/user:ghost", actor=MALLORY)
    assert ghost.status_code == 200, ghost.text
    ghost_body = ghost.json()
    assert ghost_body["records"] == []
    assert ghost_body["view"]["public_only"] is True
    assert case_id not in json.dumps(ghost_body, ensure_ascii=False)

    # Malformed subjects are 400; no internal detail/path leaks.
    for bad_subject in ("user:", "company:"):
        bad = _get(env, f"/information/credit/{bad_subject}", actor=MALLORY)
        assert bad.status_code == 400, (bad_subject, bad.text)
        assert "Traceback" not in bad.text and "sqlite" not in bad.text.lower()

    # Client-supplied as_of/now is refused on both credit routes.
    for path in (f"/information/credit/{YI}", f"/information/credit/{C}/guarantees"):
        for key, value in (("as_of", "2026-12-17T09:00:00+00:00"), ("now", "2026-12-17T09:00:00+00:00")):
            bad = _get(env, path, actor=JIA, params={key: value})
            assert bad.status_code == 400, (path, key, bad.text)
            assert bad.json()["detail"] == "client-supplied time overrides are not accepted"
            assert "Traceback" not in bad.text and "E:\\" not in bad.text and ".py" not in bad.text

    # Guarantee disclosure: client sees the registered real guarantee for this
    # case; the outsider sees only the public layer, with no case id leaked.
    client_guarantees = _get(env, f"/information/credit/{C}/guarantees", actor=JIA)
    assert client_guarantees.status_code == 200, client_guarantees.text
    client_g = client_guarantees.json()
    assert client_g["selection"]["mode"] == "ALL_READABLE_FOR_SUBJECT"
    registered = client_g["guarantees"]["layers"]["registered"]
    assert registered["status"] == "included"
    assert any(item["case_id"] == case_id for item in registered["items"])

    explicit = _get(env, f"/information/credit/{C}/guarantees", actor=JIA, params={"case_ids": case_id})
    assert explicit.status_code == 200, explicit.text
    assert explicit.json()["selection"]["mode"] == "EXPLICIT_CASE_IDS"
    assert explicit.json()["selection"]["included_case_ids"] == [case_id]
    alias = _get(env, f"/information/credit/{C}/guarantees", actor=JIA, params={"case_id": case_id})
    assert alias.status_code == 200 and alias.json()["selection"]["included_case_ids"] == [case_id]

    public_guarantees = _get(env, f"/information/credit/{C}/guarantees", actor=MALLORY)
    assert public_guarantees.status_code == 200, public_guarantees.text
    public_g = public_guarantees.json()
    assert public_g["selection"]["mode"] == "PUBLIC_ONLY"
    assert public_g["guarantees"]["layers"]["registered"]["items"] == []
    assert case_id not in json.dumps(public_g, ensure_ascii=False)

    # Unknown or unauthorised explicit case selections are the same generic 404.
    unknown_case = f"missing-{uuid4()}"
    denials = [
        _get(env, f"/information/credit/{C}/guarantees", actor=MALLORY, params={"case_ids": case_id}),
        _get(env, f"/information/credit/{C}/guarantees", actor=JIA, params={"case_ids": unknown_case}),
        _get(env, f"/information/credit/{C}/guarantees", actor=MALLORY, params={"case_ids": unknown_case}),
    ]
    for denied in denials:
        assert denied.status_code == 404, denied.text
        assert denied.json()["detail"] == GENERIC_NOT_FOUND
    assert len({d.json()["detail"] for d in denials}) == 1
    empty_selection = _get(env, f"/information/credit/{C}/guarantees", actor=JIA, params={"case_ids": ""})
    assert empty_selection.status_code == 400, empty_selection.text

    # Unknown subject without selection: empty public layer, not an oracle.
    unknown_guarantees = _get(env, "/information/credit/user:ghost/guarantees", actor=MALLORY)
    assert unknown_guarantees.status_code == 200, unknown_guarantees.text
    assert unknown_guarantees.json()["guarantees"]["layers"]["registered"]["items"] == []
    assert case_id not in unknown_guarantees.text


# ---------------------------------------------------------------------------
# 6. Read-only behaviour on an initialized room and a schema-only room
# ---------------------------------------------------------------------------


def test_reads_make_no_writes_and_do_not_initialize_world(info_env):
    env = info_env
    room = env.room1
    _, case_id = setup_monitoring_case(env)
    env.claim(B)
    env.claim(MALLORY)
    env.claim(YI)

    before = snapshot_state(room)
    reads = [
        ("/information/attestation/services", B, None),
        (f"/information/attestation/services/{C}", B, None),
        (f"/information/attestation/cases/{case_id}", JIA, None),
        (f"/information/attestation/cases/{case_id}/claims", JIA, None),
        (f"/information/attestation/cases/{case_id}/challenges", JIA, None),
        (f"/information/attestation/claims/{uuid4()}", JIA, None),
        (f"/information/attestation/challenges/{uuid4()}", JIA, None),
        (f"/information/attestation/quotes/{uuid4()}", JIA, None),
        (f"/information/credit/{YI}", YI, None),
        (f"/information/credit/{YI}", MALLORY, None),
        (f"/information/credit/{C}/guarantees", JIA, None),
        (f"/information/credit/{C}/guarantees", MALLORY, None),
        ("/information/evidence/packs/mine", B, None),
        ("/information/evidence/holdings", B, None),
        (f"/information/evidence/packs/{uuid4()}", B, None),
        (f"/information/contracts/{uuid4()}/attestation-bindings", B, None),
    ]
    for path, actor, params in reads:
        response = _get(env, path, actor=actor, params=params)
        assert response.status_code in {200, 404}, (path, response.status_code, response.text)
        assert "Traceback" not in response.text
    assert snapshot_state(room) == before

    # Schema exists but the default world was never registered: reads never
    # create agencies, accounts or events on their own.
    noworld = env.create_room(name="info-noworld", initialize_world=False, accounts=True)
    env.claim(B, noworld)
    world_before = snapshot_state(noworld)
    assert count(noworld, "attestation_services") == 0
    assert count(noworld, "events") == 0

    listed = _get(env, "/information/attestation/services", actor=B, room=noworld)
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"] == []
    assert _get(env, f"/information/attestation/services/{C}", actor=B, room=noworld).status_code == 404
    assert _get(env, f"/information/attestation/cases/{uuid4()}", actor=B, room=noworld).status_code == 404
    packs = _get(env, "/information/evidence/packs/mine", actor=B, room=noworld)
    assert packs.status_code == 200, packs.text
    assert packs.json()["packs"] == [] and packs.json()["items"] == []
    credit = _get(env, f"/information/credit/{YI}", actor=B, room=noworld)
    assert credit.status_code == 200, credit.text
    assert credit.json()["records"] == []
    assert credit.json()["initialization"]["status"] in {"schema_ready", "before_world_initialization"}
    guarantees = _get(env, f"/information/credit/{C}/guarantees", actor=B, room=noworld)
    assert guarantees.status_code == 200, guarantees.text
    assert guarantees.json()["initialization"]["status"] in {"schema_ready", "before_world_initialization"}
    assert guarantees.json()["guarantees"]["layers"]["registered"]["items"] == []
    holdings = _get(env, "/information/evidence/holdings", actor=B, room=noworld)
    assert holdings.status_code == 200, holdings.text

    assert snapshot_state(noworld) == world_before
    assert count(noworld, "attestation_services") == 0
    assert count(noworld, "events") == 0


# ---------------------------------------------------------------------------
# 6b. Contract -> attestation binding resolution route
# ---------------------------------------------------------------------------


def test_contract_binding_route_multi_binding_selection_and_generic_denials(info_env):
    env = info_env
    client = env.client
    env.claim(JIA)
    env.claim(MALLORY)
    _, case_id = setup_monitoring_case(env)

    follow = binding_for_case(case_id)
    pinned = {**follow, "accept_corrections": False}
    follow_ref = attestation_variable(follow)
    terms = {
        "attestation_bindings": [follow, pinned],
        "rules": [
            {
                "rule_id": "r1",
                "schedule": {"type": "once"},
                "condition": {"op": "==", "left": {"var": follow_ref}, "right": "ACCEPTED"},
                "actions": {
                    "transfers": [
                        {
                            "from": YI,
                            "to": JIA,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": 1.0,
                        }
                    ]
                },
            }
        ],
    }
    created = client.post(
        "/contracts/create",
        headers=env.auth(YI),
        json={
            "actor_id": YI,
            "kind": "RULES",
            "title": "multi-binding contract",
            "terms": terms,
            "parties": [YI, JIA],
            "required_signers": [YI, JIA],
        },
    )
    assert created.status_code == 200, created.text
    contract_id = created.json()["contract_id"]

    # Several declared bindings: the caller must choose one by digest.
    no_digest = _get(env, f"/information/contracts/{contract_id}/attestation-bindings", actor=YI)
    assert no_digest.status_code == 400, no_digest.text
    assert "binding_digest" in no_digest.json()["detail"]

    for binding, expected_accept_corrections in ((follow, True), (pinned, False)):
        digest = reference_binding_digest(binding)
        selected = _get(
            env,
            f"/information/contracts/{contract_id}/attestation-bindings",
            actor=YI,
            params={"binding_digest": digest},
        )
        assert selected.status_code == 200, selected.text
        result = selected.json()["binding"]
        assert result["generic"] is False
        assert result["binding"]["accept_corrections"] is expected_accept_corrections
        assert result["binding"]["case_id"] == case_id
        assert result["resolved"] is False  # no statement issued yet
        # A non-party gets the same generic 404 for a valid digest.
        denied = _get(
            env,
            f"/information/contracts/{contract_id}/attestation-bindings",
            actor=MALLORY,
            params={"binding_digest": digest},
        )
        assert denied.status_code == 404, denied.text
        assert denied.json()["detail"] == GENERIC_NOT_FOUND

    # Unknown digest and non-party without digest are generic 404s.
    unknown_digest = _get(
        env,
        f"/information/contracts/{contract_id}/attestation-bindings",
        actor=YI,
        params={"binding_digest": "0" * 64},
    )
    assert unknown_digest.status_code == 404 and unknown_digest.json()["detail"] == GENERIC_NOT_FOUND
    outsider = _get(env, f"/information/contracts/{contract_id}/attestation-bindings", actor=MALLORY)
    assert outsider.status_code == 404 and outsider.json()["detail"] == GENERIC_NOT_FOUND

    # A contract that declares no bindings has no binding resource (404), while
    # an unrelated contract id is also 404 (generic).
    plain = client.post(
        "/contracts/create",
        headers=env.auth(YI),
        json={
            "actor_id": YI,
            "kind": "CUSTOM",
            "title": "no bindings",
            "terms": {"clauses": ["plain"]},
            "parties": [YI, JIA],
            "required_signers": [YI],
        },
    )
    assert plain.status_code == 200, plain.text
    plain_id = plain.json()["contract_id"]
    none_declared = _get(env, f"/information/contracts/{plain_id}/attestation-bindings", actor=YI)
    assert none_declared.status_code == 404 and none_declared.json()["detail"] == GENERIC_NOT_FOUND
    missing_contract = _get(
        env, f"/information/contracts/{uuid4()}/attestation-bindings", actor=YI
    )
    assert missing_contract.status_code == 404
    assert missing_contract.json()["detail"] == GENERIC_NOT_FOUND


# ---------------------------------------------------------------------------
# 7. Legacy room (information tables absent): reads/writes never create schema
# ---------------------------------------------------------------------------


def test_legacy_room_reads_do_not_create_schema_and_explicit_migration_works(info_env):
    env = info_env
    legacy = env.create_room(
        name="info-legacy",
        initialize_world=False,
        legacy_missing_tables=True,
        accounts=True,
    )
    env.claim(B, legacy)
    env.claim(JIA, legacy)
    before = snapshot_state(legacy)
    tables_before = table_names(legacy)
    for table in (
        "attestation_services",
        "attestation_cases",
        "news_evidence_packs",
        "request_idempotency",
    ):
        assert table not in tables_before

    # Attestation reads: empty/not-initialized list or generic 404; no DDL.
    services = _get(env, "/information/attestation/services", actor=B, room=legacy)
    assert services.status_code == 200, services.text
    assert services.json()["items"] == []
    assert services.json()["initialization"]["status"] == "not_initialized"
    assert _get(env, f"/information/attestation/services/{C}", actor=B, room=legacy).status_code == 404
    for path in (
        f"/information/attestation/cases/{uuid4()}",
        f"/information/attestation/claims/{uuid4()}",
        f"/information/attestation/challenges/{uuid4()}",
        f"/information/attestation/quotes/{uuid4()}",
        f"/information/contracts/{uuid4()}/attestation-bindings",
    ):
        response = _get(env, path, actor=B, room=legacy)
        assert response.status_code == 404, (path, response.text)
        assert response.json()["detail"] == GENERIC_NOT_FOUND

    # Credit / guarantee reads return a structured not-initialized view.
    credit = _get(env, "/information/credit/user:ghost", actor=B, room=legacy)
    assert credit.status_code == 200, credit.text
    credit_body = credit.json()
    assert credit_body["records"] == []
    assert credit_body["initialization"]["status"] == "not_initialized"
    assert credit_body["initialization"]["missing_tables"]
    guarantees = _get(env, f"/information/credit/{C}/guarantees", actor=B, room=legacy)
    assert guarantees.status_code == 200, guarantees.text
    assert guarantees.json()["initialization"]["status"] == "not_initialized"
    assert guarantees.json()["guarantees"]["layers"]["registered"]["items"] == []
    explicit_guarantee = _get(
        env, f"/information/credit/{C}/guarantees", actor=B, room=legacy, params={"case_ids": uuid4().hex}
    )
    assert explicit_guarantee.status_code == 404 and explicit_guarantee.json()["detail"] == GENERIC_NOT_FOUND

    # Evidence reads: structured not-initialized results; no table creation.
    mine = _get(env, "/information/evidence/packs/mine", actor=B, room=legacy)
    assert mine.status_code == 200, mine.text
    assert mine.json()["ok"] is False
    assert mine.json()["status"] == "UNAVAILABLE"
    assert mine.json()["initialization"]["status"] == "not_initialized"
    pack = _get(env, f"/information/evidence/packs/{uuid4()}", actor=B, room=legacy)
    assert pack.status_code == 200, pack.text
    assert pack.json()["initialization"]["status"] == "not_initialized"
    holdings = _get(env, "/information/evidence/holdings", actor=B, room=legacy)
    assert holdings.status_code == 200, holdings.text
    # Claim/declaration references report the missing schema instead of creating it.
    for payload in (
        {"kind": "claim", "claim_id": uuid4().hex},
        {"kind": "declaration", "declaration_id": uuid4().hex},
    ):
        ref = _post(env, "/information/evidence/reference", payload, actor=B, room=legacy)
        assert ref.status_code == 200, (payload, ref.text)
        assert ref.json()["ok"] is False
        assert ref.json()["initialization"]["status"] == "not_initialized"
    # A variant reference is news-backed and still resolves without information tables.
    variant_ref = _post(
        env, "/information/evidence/reference", {"kind": "variant", "variant_id": uuid4().hex}, actor=B, room=legacy
    )
    assert variant_ref.status_code == 404
    assert variant_ref.json()["detail"] == GENERIC_NOT_FOUND

    # Writes in an unmigrated room are refused before any idempotency claim,
    # table creation, account or event write.
    write_attempts = [
        ("/information/attestation/services", {"display_name": "x", "request_key": "legacy-reg"}),
        (
            "/information/attestation/requests",
            {"service_id": C, "request": zero_money_request(), "request_key": "legacy-quote"},
        ),
        ("/information/evidence/declarations", {"text": "x", "request_key": "legacy-decl"}),
        (
            "/information/evidence/packs",
            {"items": [{"kind": "declaration", "declaration_id": "x"}], "request_key": "legacy-pack"},
        ),
        (
            f"/information/attestation/cases/{uuid4()}/challenges",
            {"grounds": "x", "request_key": "legacy-challenge"},
        ),
    ]
    for path, payload in write_attempts:
        response = _post(env, path, payload, actor=B, room=legacy)
        assert response.status_code == 503, (path, response.text)
        assert response.json()["detail"] == "information world is not initialized for this room"
        assert "Traceback" not in response.text

    after = snapshot_state(legacy)
    assert after == before
    assert "attestation_services" not in table_names(legacy)
    assert "news_evidence_packs" not in table_names(legacy)
    assert "request_idempotency" not in table_names(legacy)
    assert count(legacy, "events") == 0

    # Explicit old-room migration is a deliberate write path outside reads.
    with room_scope(legacy):
        env.set_time(D0)
        from ifrontier.services import attestation_world  # local import keeps top clean
        from ifrontier.services.game_time import economic_now

        attestation_world.ensure_room_information_schema()
        attestation_world.ensure_room_attestation_world(now=economic_now())

    migrated = _get(env, "/information/attestation/services", actor=B, room=legacy)
    assert migrated.status_code == 200, migrated.text
    assert {item["service_id"] for item in migrated.json()["items"]} == {C, D}
    migrated_credit = _get(env, f"/information/credit/{YI}", actor=B, room=legacy)
    assert migrated_credit.status_code == 200, migrated_credit.text
    assert migrated_credit.json()["initialization"]["status"] == "initialized"
    assert migrated_credit.json()["records"] == []
    # The world accounts were created at zero; migration minted no money.
    assert env.cash(C_BOND, room=legacy) == 0.0
    assert env.cash("registry:review:bond", room=legacy) == 0.0
    assert env.cash(SPONSOR, room=legacy) == BASE_CASH[SPONSOR]
