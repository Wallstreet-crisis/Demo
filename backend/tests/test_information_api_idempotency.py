"""Write idempotency, concurrency and error-contract tests for the information API.

The keyed-write protocol is exercised on the real HTTP stack: the same key with
the same payload replays the first response (and never repeats fees, cases,
materials, declarations, challenges or disclosures); the same key with a
different payload conflicts with 409 before any side effect; different keys
are different requests (no content dedupe); a failed attempt releases its key
and rolls every write back; concurrent same-key requests execute once.
"""

from __future__ import annotations

import threading
import time

from fastapi.testclient import TestClient

from ifrontier.app.main import app
from information_api_support import (
    B,
    BASE_CASH,
    BOND_FUNDING,
    C,
    C_BOND,
    C_OPERATING,
    CERT_FEE,
    CHALLENGE_DEPOSIT,
    D0,
    D30,
    D40,
    JIA,
    MALLORY,
    YI,
    count,
    info_env,  # noqa: F401 - pytest fixture
    monitoring_request,
    rows,
    setup_monitoring_case,
    source_grounds,
    zero_money_request,
)

GENERIC_NOT_FOUND = "resource not found or not accessible"
REPLAY_HEADER = "Idempotent-Replayed"


def _post(env, path: str, body: dict, *, actor: str, room: str | None = None, headers: dict | None = None):
    all_headers = env.auth(actor, room=room)
    if headers:
        all_headers.update(headers)
    return env.client.post(path, headers=all_headers, json=body)


def _get(env, path: str, *, actor: str, room: str | None = None, params: dict | None = None):
    return env.client.get(path, headers=env.auth(actor, room=room), params=params)


def _declare(env, *, actor: str, text: str, key: str, room: str | None = None, **extra):
    return _post(env, "/information/evidence/declarations", {"text": text, "request_key": key, **extra}, actor=actor, room=room)


def _challenge_case(env) -> tuple[str, str]:
    """Create a monitoring case and issue its p0 report via the real scheduler."""
    _, case_id = setup_monitoring_case(env)
    env.set_time(D30)
    cycle = env.run_scheduler_cycle()
    assert cycle["attestation"]["reports_issued"] == 1
    case = _get(env, f"/information/attestation/cases/{case_id}", actor=JIA)
    assert case.status_code == 200, case.text
    claim_id = case.json()["case"]["claims"][0]["claim_id"]
    return case_id, claim_id


# ---------------------------------------------------------------------------
# 1. Quote / accept / declaration / pack / disclosure idempotency
# ---------------------------------------------------------------------------


def test_quote_accept_failure_release_replay_conflict_and_no_content_dedupe(info_env):
    env = info_env
    room = env.room1
    env.claim(JIA)
    base_events = count(room, "events")  # two world-initialization events
    assert base_events == 2

    # 1) Automatic NPC acceptance checks the real bond capacity.  With no bond
    #    funds the offer fails; the quote is rolled back and the key released.
    request_body = {
        "service_id": C,
        "request": monitoring_request(),
        "request_key": "bond-fail-1",
    }
    failed = _post(env, "/information/attestation/requests", request_body, actor=JIA)
    assert failed.status_code == 409, failed.text
    assert "bond capacity" in failed.json()["detail"].lower()
    assert count(room, "attestation_quotes") == 0
    assert count(room, "attestation_cases") == 0
    assert count(room, "events") == base_events
    assert count(room, "request_idempotency") == 0  # claim released, not left IN_PROGRESS
    assert env.cash(JIA) == BASE_CASH[JIA]

    # 2) Fund the bond through a real contract, then retry the *same* key and
    #    payload: the earlier failure did not poison the key.
    env.fund_bond(BOND_FUNDING)
    events_after_funding = count(room, "events")
    first = _post(env, "/information/attestation/requests", request_body, actor=JIA)
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["status"] == "OFFERED"
    assert first_body["auto_accepted"] is True
    quote1 = first_body["quote_id"]
    assert count(room, "attestation_quotes") == 1
    assert count(room, "events") == events_after_funding + 2  # requested + offered
    assert count(room, "request_idempotency") == 1

    # 3) Same key + same payload replays the first response and adds nothing.
    replay = _post(env, "/information/attestation/requests", request_body, actor=JIA)
    assert replay.status_code == 200, replay.text
    assert replay.headers.get(REPLAY_HEADER) == "true"
    assert replay.json() == first_body
    assert count(room, "attestation_quotes") == 1
    assert count(room, "events") == events_after_funding + 2

    # 4) Same key + different payload conflicts before any side effect.
    changed = {
        "service_id": C,
        "request": {**monitoring_request(), "proposition_text": "另一项命题"},
        "request_key": "bond-fail-1",
    }
    conflict = _post(env, "/information/attestation/requests", changed, actor=JIA)
    assert conflict.status_code == 409, conflict.text
    assert "IDEMPOTENCY_KEY_CONFLICT" in conflict.json()["detail"]
    assert count(room, "attestation_quotes") == 1
    assert count(room, "events") == events_after_funding + 2

    # 5) A different key with the same payload is a legitimate second request.
    second = _post(
        env,
        "/information/attestation/requests",
        {**request_body, "request_key": "quote-2"},
        actor=JIA,
    )
    assert second.status_code == 200, second.text
    quote2 = second.json()["quote_id"]
    assert quote2 != quote1
    assert count(room, "attestation_quotes") == 2
    assert count(room, "events") == events_after_funding + 4

    # 6) Accept replay: one case, one fee escrow, no double charge.
    accept_body = {"request_key": "accept-1"}
    accept1 = _post(env, f"/information/attestation/requests/{quote1}/accept", accept_body, actor=JIA)
    assert accept1.status_code == 200, accept1.text
    accept1_body = accept1.json()
    case1 = accept1_body["case_id"]
    assert count(room, "attestation_cases") == 1
    assert env.cash(JIA) == BASE_CASH[JIA] - CERT_FEE
    events_after_accept = count(room, "events")
    escrow1 = rows(room, "SELECT escrow_account FROM attestation_cases WHERE case_id = ?", (case1,))[0]["escrow_account"]
    assert env.cash(escrow1) == CERT_FEE

    accept_replay = _post(env, f"/information/attestation/requests/{quote1}/accept", accept_body, actor=JIA)
    assert accept_replay.status_code == 200, accept_replay.text
    assert accept_replay.headers.get(REPLAY_HEADER) == "true"
    assert accept_replay.json() == accept1_body
    assert count(room, "attestation_cases") == 1
    assert env.cash(JIA) == BASE_CASH[JIA] - CERT_FEE
    assert count(room, "events") == events_after_accept

    # Same endpoint + same key but a different body conflicts even though the
    # extra field would have been ignored by the model.
    accept_conflict = _post(
        env,
        f"/information/attestation/requests/{quote1}/accept",
        {"request_key": "accept-1", "note": "different payload"},
        actor=JIA,
    )
    assert accept_conflict.status_code == 409, accept_conflict.text
    assert count(room, "attestation_cases") == 1
    assert env.cash(JIA) == BASE_CASH[JIA] - CERT_FEE

    # A different key on the already-accepted quote is service-idempotent: same
    # case, no second fee, no replay header because it really executed.
    accept_again = _post(
        env,
        f"/information/attestation/requests/{quote1}/accept",
        {"request_key": "accept-2"},
        actor=JIA,
    )
    assert accept_again.status_code == 200, accept_again.text
    assert accept_again.json()["idempotent"] is True
    assert accept_again.json()["case_id"] == case1
    assert accept_again.headers.get(REPLAY_HEADER) is None
    assert count(room, "attestation_cases") == 1
    assert env.cash(JIA) == BASE_CASH[JIA] - CERT_FEE

    # The key is scoped per endpoint (including the quote id): reusing
    # ``accept-1`` on the second quote opens that quote's case independently.
    accept_quote2 = _post(
        env,
        f"/information/attestation/requests/{quote2}/accept",
        {"request_key": "accept-1"},
        actor=JIA,
    )
    assert accept_quote2.status_code == 200, accept_quote2.text
    case2 = accept_quote2.json()["case_id"]
    assert case2 != case1
    assert count(room, "attestation_cases") == 2
    assert env.cash(JIA) == BASE_CASH[JIA] - 2 * CERT_FEE
    # Both guarantees are reserved against the real bond (2 x 5,000 <= 10,000).
    reservations = rows(
        room,
        "SELECT status, amount FROM attestation_bond_reservations WHERE ref_kind = 'CASE' ORDER BY rowid",
    )
    assert [row["status"] for row in reservations] == ["ACTIVE", "ACTIVE"]
    assert [float(row["amount"]) for row in reservations] == [5_000.0, 5_000.0]

    # 7) Declaration idempotency: replay, conflict, and no content dedupe.
    d1 = _declare(env, actor=B, text="声明一：同一批培训。", key="decl-1")
    assert d1.status_code == 200, d1.text
    decl1 = d1.json()["declaration"]["declaration_id"]
    assert count(room, "news_evidence_declarations") == 1
    d1_replay = _declare(env, actor=B, text="声明一：同一批培训。", key="decl-1")
    assert d1_replay.status_code == 200 and d1_replay.headers.get(REPLAY_HEADER) == "true"
    assert d1_replay.json()["declaration"]["declaration_id"] == decl1
    assert count(room, "news_evidence_declarations") == 1
    d1_conflict = _declare(env, actor=B, text="声明一（改写）", key="decl-1")
    assert d1_conflict.status_code == 409, d1_conflict.text
    assert count(room, "news_evidence_declarations") == 1
    d2 = _declare(env, actor=B, text="声明一：同一批培训。", key="decl-2")
    assert d2.status_code == 200, d2.text
    decl2 = d2.json()["declaration"]["declaration_id"]
    assert decl2 != decl1
    assert count(room, "news_evidence_declarations") == 2

    # 8) Evidence pack idempotency: same key replays/conflicts; different keys
    #    with identical content create two packs (no content-based dedupe).
    items = [{"kind": "declaration", "declaration_id": decl1}]
    pack_body = {"items": items, "purpose": "DISPUTE", "title": "幂等证据包", "request_key": "pack-1"}
    p1 = _post(env, "/information/evidence/packs", pack_body, actor=B)
    assert p1.status_code == 200, p1.text
    pack1 = p1.json()["pack"]["pack_id"]
    assert count(room, "news_evidence_packs") == 1
    p1_replay = _post(env, "/information/evidence/packs", pack_body, actor=B)
    assert p1_replay.status_code == 200 and p1_replay.headers.get(REPLAY_HEADER) == "true"
    assert p1_replay.json()["pack"]["pack_id"] == pack1
    assert count(room, "news_evidence_packs") == 1
    p1_conflict = _post(
        env, "/information/evidence/packs", {**pack_body, "title": "不同标题"}, actor=B
    )
    assert p1_conflict.status_code == 409, p1_conflict.text
    assert count(room, "news_evidence_packs") == 1
    p2 = _post(
        env, "/information/evidence/packs", {**pack_body, "request_key": "pack-2"}, actor=B
    )
    assert p2.status_code == 200, p2.text
    pack2 = p2.json()["pack"]["pack_id"]
    assert pack2 != pack1
    assert count(room, "news_evidence_packs") == 2

    # 9) Disclosure idempotency: replay, conflict, different key = second grant.
    item_id = p2.json()["items"][0]["item_id"]
    disclose_body = {"scope_type": "PUBLIC", "item_ids": [item_id], "request_key": "disc-1"}
    disc1 = _post(env, f"/information/evidence/packs/{pack2}/disclose", disclose_body, actor=B)
    assert disc1.status_code == 200, disc1.text
    disclosure1 = disc1.json()["disclosure"]["disclosure_id"]
    assert count(room, "news_evidence_disclosures") == 1
    disc_replay = _post(env, f"/information/evidence/packs/{pack2}/disclose", disclose_body, actor=B)
    assert disc_replay.status_code == 200 and disc_replay.headers.get(REPLAY_HEADER) == "true"
    assert disc_replay.json()["disclosure"]["disclosure_id"] == disclosure1
    assert count(room, "news_evidence_disclosures") == 1
    disc_conflict = _post(
        env,
        f"/information/evidence/packs/{pack2}/disclose",
        {"scope_type": "READERS", "item_ids": [item_id], "reader_ids": [MALLORY], "request_key": "disc-1"},
        actor=B,
    )
    assert disc_conflict.status_code == 409, disc_conflict.text
    assert count(room, "news_evidence_disclosures") == 1
    disc2 = _post(
        env,
        f"/information/evidence/packs/{pack2}/disclose",
        {"scope_type": "PUBLIC", "item_ids": [item_id], "request_key": "disc-2"},
        actor=B,
    )
    assert disc2.status_code == 200, disc2.text
    assert disc2.json()["disclosure"]["disclosure_id"] != disclosure1
    assert count(room, "news_evidence_disclosures") == 2


# ---------------------------------------------------------------------------
# 2. Challenge idempotency: one challenge, one deposit, one material set
# ---------------------------------------------------------------------------


def test_challenge_replay_conflict_and_no_duplicate_deposit(info_env):
    env = info_env
    room = env.room1
    env.claim(B)
    case_id, claim_id = _challenge_case(env)
    env.set_time(D40)

    decl = _declare(env, actor=B, text="挑战说明：付款回单与培训报名表对应同一批培训。", key="ch-decl-1")
    assert decl.status_code == 200, decl.text
    decl_id = decl.json()["declaration"]["declaration_id"]
    pack = _post(
        env,
        "/information/evidence/packs",
        {
            "items": [{"kind": "declaration", "declaration_id": decl_id, "label": "B 的挑战材料"}],
            "purpose": "CASE",
            "case_id": case_id,
            "title": "挑战材料包",
            "request_key": "ch-pack-1",
        },
        actor=B,
    )
    assert pack.status_code == 200, pack.text
    pack_id = pack.json()["pack"]["pack_id"]
    escrow = rows(room, "SELECT escrow_account FROM attestation_cases WHERE case_id = ?", (case_id,))[0]["escrow_account"]
    assert env.cash(escrow) == 0.0  # fee was released when the p0 report issued

    challenge_body = {
        "grounds": source_grounds(),
        "claim_id": claim_id,
        "pack_id": pack_id,
        "request_key": "ch-1",
    }
    b_cash = env.cash(B)
    filed = _post(env, f"/information/attestation/cases/{case_id}/challenges", challenge_body, actor=B)
    assert filed.status_code == 200, filed.text
    filed_body = filed.json()
    challenge_id = filed_body["challenge_id"]
    assert filed_body["deposit_paid"] is True
    assert filed_body["deposit_amount"] == CHALLENGE_DEPOSIT
    assert filed_body["pack_submission"]["ok"] is True
    assert env.cash(B) == b_cash - CHALLENGE_DEPOSIT
    assert env.cash(escrow) == CHALLENGE_DEPOSIT
    snapshot = {
        "challenges": count(room, "attestation_challenges"),
        "submissions": count(room, "news_evidence_case_submissions"),
        "materials": count(room, "attestation_materials"),
        "payments": count(room, "attestation_payments"),
        "events": count(room, "events"),
        "ledger": count(room, "ledger_entries"),
    }
    assert snapshot["challenges"] == 1
    assert snapshot["submissions"] == 1
    assert snapshot["payments"] >= 1

    # Same key + same payload: replay, no second deposit, no second submission.
    replay = _post(env, f"/information/attestation/cases/{case_id}/challenges", challenge_body, actor=B)
    assert replay.status_code == 200, replay.text
    assert replay.headers.get(REPLAY_HEADER) == "true"
    assert replay.json() == filed_body
    assert env.cash(B) == b_cash - CHALLENGE_DEPOSIT
    assert env.cash(escrow) == CHALLENGE_DEPOSIT
    after_replay = {
        "challenges": count(room, "attestation_challenges"),
        "submissions": count(room, "news_evidence_case_submissions"),
        "materials": count(room, "attestation_materials"),
        "payments": count(room, "attestation_payments"),
        "events": count(room, "events"),
        "ledger": count(room, "ledger_entries"),
    }
    assert after_replay == snapshot

    # Same key + different grounds: conflict before any side effect.
    conflict = _post(
        env,
        f"/information/attestation/cases/{case_id}/challenges",
        {**challenge_body, "grounds": source_grounds() + "（改写）"},
        actor=B,
    )
    assert conflict.status_code == 409, conflict.text
    assert "IDEMPOTENCY_KEY_CONFLICT" in conflict.json()["detail"]
    assert env.cash(B) == b_cash - CHALLENGE_DEPOSIT

    # A different key with the same evidence is refused by the case's
    # max_challenges=1 before any deposit/material change; the auto pack
    # submission of the failed attempt rolls back with the transaction.
    second_key = _post(
        env,
        f"/information/attestation/cases/{case_id}/challenges",
        {**challenge_body, "request_key": "ch-2"},
        actor=B,
    )
    assert second_key.status_code == 409, second_key.text
    assert env.cash(B) == b_cash - CHALLENGE_DEPOSIT
    assert env.cash(escrow) == CHALLENGE_DEPOSIT
    after_failed_second = {
        "challenges": count(room, "attestation_challenges"),
        "submissions": count(room, "news_evidence_case_submissions"),
        "materials": count(room, "attestation_materials"),
        "payments": count(room, "attestation_payments"),
        "events": count(room, "events"),
        "ledger": count(room, "ledger_entries"),
    }
    assert after_failed_second == snapshot

    # Client-supplied material_ids / adjudication fields are refused outright.
    for extra in (
        {"material_ids": ["m-1"]},
        {"decision": "OVERTURNED"},
        {"ruling": "OVERTURNED"},
        {"conclusion": "FOUND"},
        {"tick_at": D40},
        {"now": D40},
    ):
        bad = _post(
            env,
            f"/information/attestation/cases/{case_id}/challenges",
            {**challenge_body, **extra, "request_key": f"bad-{next(iter(extra))}"},
            actor=B,
        )
        assert bad.status_code == 400, (extra, bad.text)
    assert env.cash(B) == b_cash - CHALLENGE_DEPOSIT
    assert count(room, "attestation_challenges") == 1

    # Grounds are required and a lone challenge without evidence is at least
    # validated by the service (grounds required -> 400).
    missing_grounds = _post(
        env,
        f"/information/attestation/cases/{case_id}/challenges",
        {"claim_id": claim_id, "request_key": "ch-no-grounds"},
        actor=B,
    )
    assert missing_grounds.status_code == 400, missing_grounds.text
    assert count(room, "attestation_challenges") == 1


# ---------------------------------------------------------------------------
# 3. Concurrent same-key writes
# ---------------------------------------------------------------------------


def _run_threads(env, *, actor: str, body_builder, count_threads: int = 2):
    headers = env.auth(actor)
    barrier = threading.Barrier(count_threads)
    results: list[tuple[int, dict, str | None] | None] = [None] * count_threads
    errors: list[BaseException] = []

    def _worker(index: int) -> None:
        client = TestClient(app)
        try:
            barrier.wait(timeout=10)
            body = body_builder(index)
            response = client.post(
                "/information/evidence/declarations", headers=headers, json=body
            )
            results[index] = (
                response.status_code,
                response.json(),
                response.headers.get(REPLAY_HEADER),
            )
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)
        finally:
            client.close()

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(count_threads)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads)
    assert not errors, errors
    assert all(result is not None for result in results)
    return results  # type: ignore[return-value]


def test_concurrent_same_key_executes_once_and_different_payload_conflicts(info_env, monkeypatch):
    env = info_env
    room = env.room1
    env.claim(B)
    evidence = env.engines[room].news_evidence_service
    original = evidence.declare

    def _slow_declare(*args, **kwargs):
        # Widen the window so the second request really waits on the key lock.
        time.sleep(0.25)
        return original(*args, **kwargs)

    monkeypatch.setattr(evidence, "declare", _slow_declare)

    # Two concurrent identical requests: both succeed with the first response,
    # exactly one executes, and only one declaration row exists.
    key = "concurrent-same-1"
    payload = {"text": "并发同载荷声明", "request_key": key}
    results = _run_threads(env, actor=B, body_builder=lambda _i: payload)
    statuses = [result[0] for result in results]
    bodies = [result[1] for result in results]
    flags = [result[2] for result in results]
    assert statuses == [200, 200], results
    assert bodies[0] == bodies[1]
    assert sorted(flag is not None for flag in flags) == [False, True]
    assert [flag for flag in flags if flag is not None] == ["true"]
    assert count(room, "news_evidence_declarations", "text = ?", ("并发同载荷声明",)) == 1
    assert count(room, "request_idempotency", "request_key = ?", (key,)) == 1
    record = rows(
        room,
        "SELECT state, response_summary_json, response_body_json FROM request_idempotency WHERE request_key = ?",
        (key,),
    )[0]
    assert record["state"] == "DONE"
    assert '"status": "OK"' in record["response_summary_json"]
    assert bodies[0]["declaration"]["declaration_id"] in record["response_body_json"]

    # Two concurrent requests with the same key but different payloads: one
    # executes, the other gets 409; only the winner's declaration exists.
    key2 = "concurrent-conflict-1"
    texts = ["并发冲突载荷 A", "并发冲突载荷 B"]
    results2 = _run_threads(
        env, actor=B, body_builder=lambda i: {"text": texts[i], "request_key": key2}
    )
    statuses2 = sorted(result[0] for result in results2)
    assert statuses2 == [200, 409], results2
    winner_index = next(i for i, result in enumerate(results2) if result[0] == 200)
    loser_index = 1 - winner_index
    assert "IDEMPOTENCY_KEY_CONFLICT" in results2[loser_index][1]["detail"]
    rows_for_key = rows(
        room,
        "SELECT text FROM news_evidence_declarations WHERE request_key = ? AND recorded_by = ?",
        (key2, B),
    )
    assert len(rows_for_key) == 1
    assert rows_for_key[0]["text"] == texts[winner_index]
    assert count(room, "request_idempotency", "request_key = ?", (key2,)) == 1
    assert count(room, "news_evidence_declarations", "text = ?", (texts[loser_index],)) == 0


# ---------------------------------------------------------------------------
# 4. Error mapping, key validation and forbidden trusted fields
# ---------------------------------------------------------------------------


def test_error_mapping_key_validation_and_forbidden_trusted_fields(info_env):
    env = info_env
    room = env.room1
    client = env.client
    env.claim(B)
    env.claim(JIA)
    base_declarations = count(room, "news_evidence_declarations")
    base_quotes = count(room, "attestation_quotes")
    base_events = count(room, "events")

    # Missing key.
    missing_key = _post(env, "/information/evidence/declarations", {"text": "x"}, actor=B)
    assert missing_key.status_code == 400, missing_key.text
    assert "request_key or Idempotency-Key is required" in missing_key.json()["detail"]
    # Header / body disagreement.
    disagree = client.post(
        "/information/evidence/declarations",
        headers={**env.auth(B), "Idempotency-Key": "header-key"},
        json={"text": "x", "request_key": "body-key"},
    )
    assert disagree.status_code == 400, disagree.text
    assert "IDEMPOTENCY_KEY_CONFLICT" in disagree.json()["detail"]
    # Invalid key length.
    too_long = _declare(env, actor=B, text="x", key="k" * 201)
    assert too_long.status_code == 400, too_long.text
    # Malformed JSON / non-object body.
    bad_json = client.post(
        "/information/evidence/declarations",
        headers={**env.auth(B), "Content-Type": "application/json"},
        content="{not-json",
    )
    assert bad_json.status_code == 400, bad_json.text
    assert bad_json.json()["detail"] == "invalid JSON body"
    list_body = client.post(
        "/information/evidence/declarations", headers=env.auth(B), json=[1, 2, 3]
    )
    assert list_body.status_code == 400, list_body.text
    assert list_body.json()["detail"] == "request body must be a JSON object"

    # Trusted time / adjudication fields are refused on quote creation.
    quote_request = monitoring_request()
    for extra in (
        {"now": D0},
        {"as_of": D0},
        {"current_time": D0},
        {"ruling": "FOUND"},
        {"conclusion": "FOUND"},
        {"verdict": "OVERTURNED"},
        {"tick_at": D0},
    ):
        bad = _post(
            env,
            "/information/attestation/requests",
            {"service_id": C, "request": quote_request, "request_key": f"bad-{next(iter(extra))}", **extra},
            actor=JIA,
        )
        assert bad.status_code == 400, (extra, bad.text)
    assert count(room, "attestation_quotes") == base_quotes
    assert count(room, "events") == base_events

    # Declaration validation: empty text, future/invalid self-asserted time.
    empty = _declare(env, actor=B, text="   ", key="empty-decl")
    assert empty.status_code == 400, empty.text
    future = _declare(
        env, actor=B, text="future", key="future-decl", declared_at="2099-01-01T00:00:00+00:00"
    )
    assert future.status_code == 400, future.text
    assert future.json()["detail"] == "declared_at cannot be in the future"
    invalid_time = _declare(env, actor=B, text="bad-time", key="bad-time", declared_at="not-a-date")
    assert invalid_time.status_code == 400, invalid_time.text
    assert "declared_at" in invalid_time.json()["detail"]
    assert count(room, "news_evidence_declarations") == base_declarations

    # Unknown evidence kind / unsupported pack purpose are 400; no rows appear.
    bad_kind = _post(
        env, "/information/evidence/reference", {"kind": "telepathy", "request_key": "bad-kind"}, actor=B
    )
    assert bad_kind.status_code == 400, bad_kind.text
    bad_purpose = _post(
        env,
        "/information/evidence/packs",
        {"items": [{"kind": "declaration", "declaration_id": "x"}], "purpose": "PARTY", "request_key": "bad-purpose"},
        actor=B,
    )
    assert bad_purpose.status_code == 400, bad_purpose.text
    assert count(room, "news_evidence_packs") == 0

    # Generic 404 for missing resources and a generic conflict/state error;
    # none of the error bodies carry tracebacks, SQL, or filesystem paths.
    missing_case = _get(env, f"/information/attestation/cases/{'0' * 36}", actor=JIA)
    assert missing_case.status_code == 404
    assert missing_case.json()["detail"] == GENERIC_NOT_FOUND
    for response in (missing_key, disagree, too_long, bad_json, list_body, empty, future, bad_kind, bad_purpose):
        text = response.text
        for marker in ("Traceback", "sqlite", "sqlite3", "E:\\", "C:\\", ".py", "SELECT ", "INSERT "):
            assert marker not in text, (marker, text)
    assert count(room, "news_evidence_declarations") == base_declarations
    assert count(room, "news_evidence_packs") == 0
