"""Service exit routes: controller-only, idempotent begin/complete exit.

Covers the two thin routes added for the formal "seventh guarantee" exit flow:
only a player agency's controller may begin or complete its exit (the default
registry identity cannot be operated by a player token); repeated calls and
keyed retries do not repeat events/state changes; same key + different payload
conflicts; new orders/offers stop while existing cases remain readable.
"""

from __future__ import annotations

from information_api_support import (
    B,
    C,
    C_BOND,
    JIA,
    MALLORY,
    count,
    info_env,  # noqa: F401 - pytest fixture
    rows,
    zero_money_request,
)

GENERIC_NOT_FOUND = "resource not found or not accessible"
REPLAY_HEADER = "Idempotent-Replayed"
SERVICE_ID = "agency:exit"


def _post(env, path: str, body: dict, *, actor: str, headers: dict | None = None):
    all_headers = env.auth(actor)
    if headers:
        all_headers.update(headers)
    return env.client.post(path, headers=all_headers, json=body)


def _get(env, path: str, *, actor: str):
    return env.client.get(path, headers=env.auth(actor))


def _service_status(env, room: str) -> str:
    row = rows(room, "SELECT status FROM attestation_services WHERE service_id = ?", (SERVICE_ID,))
    return str(row[0]["status"])


def test_service_exit_controller_only_idempotent_and_stops_new_orders(info_env, monkeypatch):
    env = info_env
    room = env.room1
    client = env.client
    env.claim(B)
    env.claim(JIA)
    env.claim(MALLORY)

    # Register B's player agency and open three real quotes:
    #  * quote A: accepted -> existing case must keep working after exit;
    #  * quote B: still REQUESTED -> cannot be answered once EXITING;
    #  * quote C: OFFERED -> cannot be accepted once EXITING.
    registered = _post(
        env,
        "/information/attestation/services",
        {
            "service_id": SERVICE_ID,
            "display_name": "退出测试核验社",
            "pricing": {"one_time_fee": 0.0, "currency": "CASH"},
            "request_key": "exit-reg-1",
        },
        actor=B,
    )
    assert registered.status_code == 200, registered.text
    assert registered.json()["service"]["controller_id"] == B

    def _request(key: str):
        response = _post(
            env,
            "/information/attestation/requests",
            {
                "service_id": SERVICE_ID,
                "request": zero_money_request(),
                "request_key": key,
            },
            actor=JIA,
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "REQUESTED"
        return response.json()["quote_id"]

    quote_a = _request("exit-quote-a")
    quote_b = _request("exit-quote-b")
    quote_c = _request("exit-quote-c")

    # Controller accepts A and C; B stays REQUESTED.
    for qid, key in ((quote_a, "exit-offer-a"), (quote_c, "exit-offer-c")):
        offered = _post(
            env,
            f"/information/attestation/requests/{qid}/respond",
            {"decision": "ACCEPT", "request_key": key},
            actor=B,
        )
        assert offered.status_code == 200, offered.text
        assert offered.json()["status"] == "OFFERED"
    accepted_a = _post(
        env,
        f"/information/attestation/requests/{quote_a}/accept",
        {"request_key": "exit-accept-a"},
        actor=JIA,
    )
    assert accepted_a.status_code == 200, accepted_a.text
    case_a = accepted_a.json()["case_id"]
    assert count(room, "attestation_cases") == 1

    # 1) Non-controllers cannot begin or complete exit; missing/default
    #    services are also generic 404, and an admin token is not a player.
    baseline_status = _service_status(env, room)
    baseline_events = count(room, "events")
    monkeypatch.setenv("IF_ADMIN_TOKEN", "admin-secret-information")
    admin_header = {"X-Admin-Token": "admin-secret-information"}
    for actor, path, extra in (
        (JIA, "begin-exit", None),
        (MALLORY, "begin-exit", None),
        (JIA, "begin-exit", admin_header),
        (MALLORY, "complete-exit", None),
        (JIA, "complete-exit", admin_header),
    ):
        denied = _post(
            env,
            f"/information/attestation/services/{SERVICE_ID}/{path}",
            {"note": "forged", "request_key": f"denied-{actor}-{path}"},
            actor=actor,
            headers=extra,
        )
        assert denied.status_code == 404, (actor, path, denied.text)
        assert denied.json()["detail"] == GENERIC_NOT_FOUND
    assert _service_status(env, room) == baseline_status
    assert count(room, "events") == baseline_events

    # Default registry: a player token (even with the admin header) cannot
    # operate it; admin-only requests remain 401.
    for actor in (JIA, MALLORY):
        default_denied = _post(
            env,
            f"/information/attestation/services/{C}/begin-exit",
            {"request_key": f"default-begin-{actor}"},
            actor=actor,
            headers=admin_header,
        )
        assert default_denied.status_code == 404, (actor, default_denied.text)
        assert default_denied.json()["detail"] == GENERIC_NOT_FOUND
    admin_only = client.post(
        f"/information/attestation/services/{C}/begin-exit",
        headers={"X-Room-Id": room, **admin_header},
        json={"request_key": "default-begin-admin"},
    )
    assert admin_only.status_code == 401
    default_row = rows(room, "SELECT status FROM attestation_services WHERE service_id = ?", (C,))
    assert default_row[0]["status"] == "ACTIVE"
    missing = _post(
        env,
        f"/information/attestation/services/agency:missing/begin-exit",
        {"request_key": "missing-begin"},
        actor=B,
    )
    assert missing.status_code == 404 and missing.json()["detail"] == GENERIC_NOT_FOUND

    # Trusted/result fields are refused on exit writes; state is unchanged.
    for bad_body, expected in (
        ({"now": "2026-12-17T09:00:00+00:00", "request_key": "exit-bad-now"}, 400),
        ({"status": "TERMINATED", "request_key": "exit-bad-status"}, 400),
        ({"result": {"status": "EXITING"}, "request_key": "exit-bad-result"}, 400),
        ({"idempotent": True, "request_key": "exit-bad-idem"}, 400),
        ({"actor_id": JIA, "request_key": "exit-bad-actor"}, 403),
    ):
        bad = _post(
            env,
            f"/information/attestation/services/{SERVICE_ID}/begin-exit",
            bad_body,
            actor=B,
        )
        assert bad.status_code == expected, (bad_body, bad.text)
        assert "Traceback" not in bad.text
    assert _service_status(env, room) == baseline_status
    assert count(room, "events") == baseline_events

    # 2) Controller begins exit.  One real state change/event; keyed replay and
    #    different-key retries add nothing.
    begin_body = {"note": "暂停受理新委托", "request_key": "exit-begin-1"}
    begun = _post(
        env, f"/information/attestation/services/{SERVICE_ID}/begin-exit", begin_body, actor=B
    )
    assert begun.status_code == 200, begun.text
    begun_body = begun.json()
    assert begun_body["service"]["service_id"] == SERVICE_ID
    assert begun_body["service"]["status"] == "EXITING"
    assert begun_body["result"] == {"service_id": SERVICE_ID, "status": "EXITING"}
    assert begun_body["status"] == "EXITING"
    assert begun_body["idempotent"] is False
    assert _service_status(env, room) == "EXITING"
    events_after_begin = count(room, "events")
    assert events_after_begin == baseline_events + 1
    exiting_events = rows(
        room,
        "SELECT event_type FROM events WHERE event_type LIKE '%service_exiting%' ORDER BY rowid",
    )
    assert len(exiting_events) == 1

    replay = _post(
        env, f"/information/attestation/services/{SERVICE_ID}/begin-exit", begin_body, actor=B
    )
    assert replay.status_code == 200, replay.text
    assert replay.headers.get(REPLAY_HEADER) == "true"
    assert replay.json() == begun_body
    assert count(room, "events") == events_after_begin
    conflict = _post(
        env,
        f"/information/attestation/services/{SERVICE_ID}/begin-exit",
        {**begin_body, "note": "different payload"},
        actor=B,
    )
    assert conflict.status_code == 409, conflict.text
    assert "IDEMPOTENCY_KEY_CONFLICT" in conflict.json()["detail"]
    assert count(room, "events") == events_after_begin
    again = _post(
        env,
        f"/information/attestation/services/{SERVICE_ID}/begin-exit",
        {"note": "again", "request_key": "exit-begin-2"},
        actor=B,
    )
    assert again.status_code == 200, again.text
    assert again.json()["idempotent"] is True
    assert again.json()["status"] == "EXITING"
    assert count(room, "events") == events_after_begin

    # 3) While EXITING, new orders/offers cannot be created or accepted, but
    #    the existing case remains readable to its readers.
    new_request = _post(
        env,
        "/information/attestation/requests",
        {"service_id": SERVICE_ID, "request": zero_money_request(), "request_key": "exit-new-quote"},
        actor=JIA,
    )
    assert new_request.status_code in {409, 503}, new_request.text
    assert "Traceback" not in new_request.text
    quote_count_now = count(room, "attestation_quotes")
    assert quote_count_now == 3

    respond_b = _post(
        env,
        f"/information/attestation/requests/{quote_b}/respond",
        {"decision": "ACCEPT", "request_key": "exit-offer-b"},
        actor=B,
    )
    assert respond_b.status_code in {409, 503}, respond_b.text
    quote_b_row = rows(room, "SELECT status FROM attestation_quotes WHERE quote_id = ?", (quote_b,))
    assert quote_b_row[0]["status"] == "REQUESTED"

    accept_c = _post(
        env,
        f"/information/attestation/requests/{quote_c}/accept",
        {"request_key": "exit-accept-c"},
        actor=JIA,
    )
    assert accept_c.status_code in {409, 503}, accept_c.text
    assert count(room, "attestation_cases") == 1

    existing = _get(env, f"/information/attestation/cases/{case_a}", actor=JIA)
    assert existing.status_code == 200, existing.text
    assert existing.json()["case"]["case_id"] == case_a
    assert _get(env, f"/information/attestation/cases/{case_a}", actor=B).status_code == 200
    assert _get(env, f"/information/attestation/cases/{case_a}", actor=MALLORY).status_code == 404

    # Non-controller complete-exit while EXITING is still generic 404.
    denied_complete = _post(
        env,
        f"/information/attestation/services/{SERVICE_ID}/complete-exit",
        {"request_key": "exit-complete-denied"},
        actor=JIA,
    )
    assert denied_complete.status_code == 404
    assert _service_status(env, room) == "EXITING"
    assert count(room, "events") == events_after_begin

    # 4) Controller completes exit: one real termination/event; repeated calls
    #    (keyed replay or a new key) are idempotent and do not grow events.
    complete_body = {"note": "完成退出", "request_key": "exit-complete-1"}
    completed = _post(
        env,
        f"/information/attestation/services/{SERVICE_ID}/complete-exit",
        complete_body,
        actor=B,
    )
    assert completed.status_code == 200, completed.text
    completed_body = completed.json()
    assert completed_body["service"]["status"] == "TERMINATED"
    assert completed_body["result"] == {"service_id": SERVICE_ID, "status": "TERMINATED"}
    assert completed_body["idempotent"] is False
    assert _service_status(env, room) == "TERMINATED"
    events_after_complete = count(room, "events")
    assert events_after_complete == events_after_begin + 1
    exit_events = rows(
        room,
        "SELECT event_type FROM events WHERE event_type LIKE '%service_exited%' ORDER BY rowid",
    )
    assert len(exit_events) == 1

    complete_replay = _post(
        env,
        f"/information/attestation/services/{SERVICE_ID}/complete-exit",
        complete_body,
        actor=B,
    )
    assert complete_replay.status_code == 200, complete_replay.text
    assert complete_replay.headers.get(REPLAY_HEADER) == "true"
    assert complete_replay.json() == completed_body
    assert count(room, "events") == events_after_complete

    complete_again = _post(
        env,
        f"/information/attestation/services/{SERVICE_ID}/complete-exit",
        {"note": "again", "request_key": "exit-complete-2"},
        actor=B,
    )
    assert complete_again.status_code == 200, complete_again.text
    assert complete_again.json()["idempotent"] is True
    assert complete_again.json()["status"] == "TERMINATED"
    assert count(room, "events") == events_after_complete
    assert count(room, "attestation_cases") == 1

    # A terminated agency cannot be put back into EXITING; complete-exit stays
    # idempotent and non-controllers remain denied.
    begin_after = _post(
        env,
        f"/information/attestation/services/{SERVICE_ID}/begin-exit",
        {"request_key": "exit-begin-after"},
        actor=B,
    )
    assert begin_after.status_code == 409, begin_after.text
    assert _service_status(env, room) == "TERMINATED"
    assert count(room, "events") == events_after_complete
    denied_after = _post(
        env,
        f"/information/attestation/services/{SERVICE_ID}/complete-exit",
        {"request_key": "exit-complete-denied-after"},
        actor=MALLORY,
    )
    assert denied_after.status_code == 404
    assert _get(env, f"/information/attestation/cases/{case_a}", actor=JIA).status_code == 200
    # No money moved during registration/exit (zero-money quotes and case).
    assert env.cash(C_BOND) == 0.0
