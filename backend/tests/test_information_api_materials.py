"""Working-paper routes: submit / list / get with visibility and idempotency.

Covers the thin ``/information/attestation/.../materials`` routes added for
formal room acceptance: only authorised submitters may write, the case reader
list is filtered per material visibility, content is only returned to an
authorised reader, and forbidden/missing targets stay generic.
"""

from __future__ import annotations

import json

from information_api_support import (
    B,
    D0,
    JIA,
    MALLORY,
    count,
    info_env,  # noqa: F401 - pytest fixture
    rows,
    setup_monitoring_case,
)

GENERIC_NOT_FOUND = "resource not found or not accessible"
REPLAY_HEADER = "Idempotent-Replayed"
MATERIALS = "attestation_materials"


def _post(env, path: str, body: dict, *, actor: str, room: str | None = None):
    return env.client.post(path, headers=env.auth(actor, room=room), json=body)


def _get(env, path: str, *, actor: str, room: str | None = None, params: dict | None = None):
    return env.client.get(path, headers=env.auth(actor, room=room), params=params)


def _material_ids(items: list[dict]) -> set[str]:
    return {str(item["material_id"]) for item in items}


def test_case_material_submit_list_get_visibility_and_idempotency(info_env):
    env = info_env
    room = env.room1
    env.claim(B)
    env.claim(JIA)
    env.claim(MALLORY)
    _, case_id = setup_monitoring_case(env)
    base_events = count(room, "events")
    assert count(room, MATERIALS) == 0

    # 1) Authorised submitter (authorized reader B) submits a case-visible
    #    working paper.  The response carries the material id + metadata, not
    #    the text body.
    body = {
        "title": "B 的初步材料",
        "text": "培训报名表：乙公司三名员工报名竞争情报课程。",
        "content": {"note": "statement + attachment index", "signals": ["violation"]},
        "visibility": "CASE_PARTIES",
        "request_key": "mat-1",
    }
    submitted = _post(env, f"/information/attestation/cases/{case_id}/materials", body, actor=B)
    assert submitted.status_code == 200, submitted.text
    submitted_body = submitted.json()
    material_id = submitted_body["material_id"]
    assert submitted_body["idempotent"] is False
    assert submitted_body["status"] == "ACTIVE"
    assert submitted_body["material"]["case_id"] == case_id
    assert submitted_body["material"]["submitted_by"] == B
    assert submitted_body["material"]["visibility"] == "CASE_PARTIES"
    assert submitted_body["material"]["source"] == "THIRD_PARTY"
    assert "text" not in submitted_body["material"]
    assert count(room, MATERIALS) == 1
    events_after_first = count(room, "events")
    assert events_after_first == base_events + 1

    # Same key + same payload replays; no second material or event.
    replay = _post(env, f"/information/attestation/cases/{case_id}/materials", body, actor=B)
    assert replay.status_code == 200, replay.text
    assert replay.headers.get(REPLAY_HEADER) == "true"
    assert replay.json() == submitted_body
    assert count(room, MATERIALS) == 1
    assert count(room, "events") == events_after_first
    # Same key + different content conflicts before any write.
    conflict = _post(
        env,
        f"/information/attestation/cases/{case_id}/materials",
        {**body, "text": "不同内容"},
        actor=B,
    )
    assert conflict.status_code == 409, conflict.text
    assert count(room, MATERIALS) == 1
    # A different key with the same content is a new version/material.
    second = _post(
        env,
        f"/information/attestation/cases/{case_id}/materials",
        {**body, "request_key": "mat-1b"},
        actor=B,
    )
    assert second.status_code == 200, second.text
    assert second.json()["material_id"] != material_id
    assert count(room, MATERIALS) == 2
    # Keep the case tidy for the visibility checks below: supersede the copy.
    replace_target = material_id

    # 2) The case client (reader) lists metadata only by default, gets full
    #    content for one readable material, and sees the declared version map.
    listed = _get(env, f"/information/attestation/cases/{case_id}/materials", actor=JIA)
    assert listed.status_code == 200, listed.text
    items = listed.json()["items"]
    assert material_id in _material_ids(items)
    listed_item = next(item for item in items if item["material_id"] == material_id)
    assert "text" not in listed_item and "content" not in listed_item
    assert listed_item["title"] == "B 的初步材料"
    listed_full = _get(
        env,
        f"/information/attestation/cases/{case_id}/materials",
        actor=JIA,
        params={"include_content": "true"},
    )
    assert listed_full.status_code == 200, listed_full.text
    full_item = next(
        item for item in listed_full.json()["items"] if item["material_id"] == material_id
    )
    assert "培训报名表" in full_item["text"]
    assert full_item["content"]["signals"] == ["violation"]

    one = _get(env, f"/information/attestation/materials/{material_id}", actor=JIA)
    assert one.status_code == 200, one.text
    one_body = one.json()["material"]
    assert one_body["material_id"] == material_id
    assert "培训报名表" in one_body["text"]
    assert one_body["content"]["note"] == "statement + attachment index"

    # An unrelated player cannot list or read any material of the case.
    for path in (
        f"/information/attestation/cases/{case_id}/materials",
        f"/information/attestation/materials/{material_id}",
    ):
        denied = _get(env, path, actor=MALLORY)
        assert denied.status_code == 404, (path, denied.text)
        assert denied.json()["detail"] == GENERIC_NOT_FOUND

    # 3) Visibility split: reviewer-only, service-only and private working
    #    papers are not exposed to a case reader who is not authorised.
    reviewer_only = _post(
        env,
        f"/information/attestation/cases/{case_id}/materials",
        {
            "title": "线人身份底稿",
            "text": "SECRET-REVIEWER-ONLY",
            "content": {"note": "reviewer only"},
            "visibility": "REVIEWER_ONLY",
            "request_key": "mat-rev-1",
        },
        actor=B,
    )
    assert reviewer_only.status_code == 200, reviewer_only.text
    rev_id = reviewer_only.json()["material_id"]

    service_only = _post(
        env,
        f"/information/attestation/cases/{case_id}/materials",
        {
            "title": "服务方内部材料",
            "text": "SECRET-SERVICE-ONLY",
            "content": {"note": "service only"},
            "visibility": "SERVICE_ONLY",
            "request_key": "mat-svc-1",
        },
        actor=B,
    )
    assert service_only.status_code == 200, service_only.text
    svc_id = service_only.json()["material_id"]

    private_granted = _post(
        env,
        f"/information/attestation/cases/{case_id}/materials",
        {
            "title": "私下说明",
            "text": "PRIVATE-TO-JIA",
            "content": {"note": "private with an explicit reader"},
            "visibility": "PRIVATE",
            "authorized_readers": [JIA],
            "request_key": "mat-priv-1",
        },
        actor=B,
    )
    assert private_granted.status_code == 200, private_granted.text
    priv_id = private_granted.json()["material_id"]

    # JIA (case reader, named private reader): sees CASE materials + the
    # explicitly authorised private one; never reviewer-only/service-only.
    jia_items = _get(
        env,
        f"/information/attestation/cases/{case_id}/materials",
        actor=JIA,
        params={"include_content": "true"},
    ).json()["items"]
    jia_ids = _material_ids(jia_items)
    assert material_id in jia_ids
    assert priv_id in jia_ids
    assert rev_id not in jia_ids
    assert svc_id not in jia_ids
    jia_blob = json.dumps(jia_items, ensure_ascii=False)
    assert "SECRET-REVIEWER-ONLY" not in jia_blob
    assert "SECRET-SERVICE-ONLY" not in jia_blob
    assert "PRIVATE-TO-JIA" in jia_blob
    assert _get(env, f"/information/attestation/materials/{rev_id}", actor=JIA).status_code == 404
    assert _get(env, f"/information/attestation/materials/{svc_id}", actor=JIA).status_code == 404
    assert _get(env, f"/information/attestation/materials/{priv_id}", actor=JIA).status_code == 200

    # Mallory is neither a case reader nor a named private reader.
    for target in (material_id, rev_id, svc_id, priv_id):
        denied = _get(env, f"/information/attestation/materials/{target}", actor=MALLORY)
        assert denied.status_code == 404, (target, denied.text)
        assert denied.json()["detail"] == GENERIC_NOT_FOUND
    assert _get(
        env, f"/information/attestation/cases/{case_id}/materials", actor=MALLORY
    ).status_code == 404

    # The submitter can read their own reviewer-only / service-only materials;
    # the reviewer-only and service-only bodies never appear in JIA's view.
    assert _get(env, f"/information/attestation/materials/{rev_id}", actor=B).status_code == 200
    assert _get(env, f"/information/attestation/materials/{svc_id}", actor=B).status_code == 200

    # 4) Replacement: a new version under the same root; old version exists but
    #    the new one is the active current material.
    replacement = _post(
        env,
        f"/information/attestation/cases/{case_id}/materials",
        {
            "title": "B 的初步材料（修订）",
            "text": "修订后的材料文本。",
            "content": {"note": "replacement", "signals": ["violation"]},
            "visibility": "CASE_PARTIES",
            "replaces_material_id": replace_target,
            "request_key": "mat-replace-1",
        },
        actor=B,
    )
    assert replacement.status_code == 200, replacement.text
    replacement_id = replacement.json()["material_id"]
    assert replacement_id != replace_target
    replacement_meta = replacement.json()["material"]
    assert replacement_meta["version"] == 2
    assert replacement_meta["root_material_id"] == one_body["root_material_id"]
    assert replacement_meta["replaces_material_id"] == replace_target
    old_row = rows(room, "SELECT status FROM attestation_materials WHERE material_id = ?", (replace_target,))
    assert old_row[0]["status"] == "SUPERSEDED"
    new_row = rows(room, "SELECT status, version FROM attestation_materials WHERE material_id = ?", (replacement_id,))
    assert new_row[0]["status"] == "ACTIVE" and int(new_row[0]["version"]) == 2
    assert _get(env, f"/information/attestation/materials/{replacement_id}", actor=JIA).status_code == 200

    # 5) Unauthorised submitter, invalid visibility, missing title and trusted
    #    fields are refused without creating any material row.
    before_denials = count(room, MATERIALS)
    outsider_submit = _post(
        env,
        f"/information/attestation/cases/{case_id}/materials",
        {"title": "mallory material", "text": "x", "request_key": "mat-denied-1"},
        actor=MALLORY,
    )
    assert outsider_submit.status_code == 404, outsider_submit.text
    assert outsider_submit.json()["detail"] == GENERIC_NOT_FOUND
    for bad_body, expected_status in (
        ({"title": "public?", "visibility": "PUBLIC", "request_key": "mat-bad-vis"}, 400),
        ({"title": "", "text": "x", "request_key": "mat-bad-title"}, 400),
        ({"title": "no-title", "now": D0, "request_key": "mat-bad-now"}, 400),
        ({"title": "no-ruling", "ruling": "FOUND", "request_key": "mat-bad-ruling"}, 400),
        ({"title": "forged", "actor_id": JIA, "request_key": "mat-bad-actor"}, 403),
    ):
        bad = _post(
            env, f"/information/attestation/cases/{case_id}/materials", bad_body, actor=B
        )
        assert bad.status_code == expected_status, (bad_body, bad.text)
        assert "Traceback" not in bad.text
    assert count(room, MATERIALS) == before_denials
    # Missing case is a generic 404 (no existence signal).
    missing_case = _post(
        env,
        f"/information/attestation/cases/{'0' * 36}/materials",
        {"title": "x", "request_key": "mat-missing-case"},
        actor=B,
    )
    assert missing_case.status_code == 404, missing_case.text
    assert missing_case.json()["detail"] == GENERIC_NOT_FOUND
    assert count(room, MATERIALS) == before_denials
