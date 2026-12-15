from __future__ import annotations

import sys
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import api, room_engine
from ifrontier.app.main import app
from ifrontier.infra.sqlite import db, schema
from ifrontier.infra.sqlite.ledger import create_account


ALICE = "user:alice"
BOB = "user:bob"


@pytest.fixture
def auth_env(tmp_path, monkeypatch):
    room = f"auth-{uuid4().hex[:10]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    monkeypatch.setattr(api._commonbot_emergency_runner, "maybe_react", lambda **kw: [])
    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"auth-test-secret-{uuid4().hex}")
    monkeypatch.delenv("IF_ADMIN_TOKEN", raising=False)
    token = db.room_id_var.set(room)
    schema.init_schema()
    create_account(ALICE, owner_type="user", initial_cash=10_000.0)
    create_account(BOB, owner_type="user", initial_cash=10_000.0)
    client = TestClient(app)
    headers = {"X-Room-Id": room}
    try:
        yield client, headers, room
    finally:
        db.close_connection(room)
        db.room_id_var.reset(token)


def _claim(client: TestClient, headers: dict[str, str], actor: str) -> str:
    resp = client.post("/auth/claim", json={"actor_id": actor}, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


def test_claim_is_first_come_and_token_is_room_bound(auth_env, monkeypatch):
    client, headers, room = auth_env
    token = _claim(client, headers, ALICE)
    auth = {**headers, "X-Player-Token": token}
    assert client.get(f"/news/inbox/{ALICE}", headers=auth).status_code == 200
    assert client.get("/auth/me", headers=auth).json()["actor_id"] == ALICE
    assert client.get("/auth/me", headers=headers).status_code == 401

    # B cannot take over an already claimed identity.
    takeover = client.post("/auth/claim", json={"actor_id": ALICE}, headers=headers)
    assert takeover.status_code == 403
    again = client.post("/auth/claim", json={"actor_id": ALICE}, headers=auth)
    assert again.status_code == 200

    # A token is bound to this room and cannot be replayed in another room.
    other_room = f"auth-other-{uuid4().hex[:8]}"
    other_token = db.room_id_var.set(other_room)
    try:
        schema.init_schema()
    finally:
        db.room_id_var.reset(other_token)
    other_headers = {**headers, "X-Room-Id": other_room}
    assert client.get(f"/news/inbox/{ALICE}", headers=other_headers).status_code == 401
    assert client.get(
        f"/news/inbox/{ALICE}", headers={**other_headers, "X-Player-Token": token}
    ).status_code == 401

    # Tampered tokens are rejected.
    assert client.get(
        f"/news/inbox/{ALICE}", headers={**headers, "X-Player-Token": token + "x"}
    ).status_code == 401


def test_actor_identity_in_body_cannot_be_forged(auth_env):
    client, headers, _ = auth_env
    token = _claim(client, headers, BOB)
    bob_auth = {**headers, "X-Player-Token": token}

    follow = client.post(
        "/social/follow",
        json={"follower_id": ALICE, "followee_id": BOB},
        headers=bob_auth,
    )
    assert follow.status_code == 403
    allowed = client.post(
        "/social/follow",
        json={"follower_id": BOB, "followee_id": ALICE},
        headers=bob_auth,
    )
    assert allowed.status_code == 200

    # Reading another player's inbox with a valid but different token is denied.
    assert client.get(f"/news/inbox/{ALICE}", headers=bob_auth).status_code == 403
    # Missing token is denied on sensitive routes.
    assert client.get(f"/news/inbox/{ALICE}", headers=headers).status_code == 401


@pytest.mark.parametrize("actor", ["author", "system", "system:tick", "bot:inst:1", "gm:root"])
def test_reserved_identities_cannot_be_claimed(auth_env, actor):
    client, headers, _ = auth_env
    resp = client.post("/auth/claim", json={"actor_id": actor}, headers=headers)
    assert resp.status_code == 403


def test_unknown_identity_cannot_be_claimed(auth_env):
    client, headers, _ = auth_env
    resp = client.post("/auth/claim", json={"actor_id": "user:nobody"}, headers=headers)
    assert resp.status_code == 404


def test_studio_and_debug_require_admin_token(auth_env, monkeypatch):
    client, headers, _ = auth_env
    assert client.get("/studio/news/cards", params={"actor_id": "author"}, headers=headers).status_code == 403
    assert client.get("/debug/news/chains", headers=headers).status_code == 403

    monkeypatch.setenv("IF_ADMIN_TOKEN", "admin-secret")
    monkeypatch.setenv("IF_NEWS_DEBUG", "1")
    wrong = client.get(
        "/studio/news/cards",
        params={"actor_id": "author"},
        headers={**headers, "X-Admin-Token": "wrong"},
    )
    assert wrong.status_code == 403
    ok = client.get(
        "/studio/news/cards",
        params={"actor_id": "author"},
        headers={**headers, "X-Admin-Token": "admin-secret"},
    )
    assert ok.status_code == 200
    debug_ok = client.get(
        "/debug/news/chains",
        headers={**headers, "X-Admin-Token": "admin-secret"},
    )
    assert debug_ok.status_code == 200


def test_clock_controls_require_admin_token(auth_env, monkeypatch):
    client, headers, _ = auth_env
    assert client.get("/admin/clock", headers=headers).status_code == 403
    monkeypatch.setenv("IF_ADMIN_TOKEN", "admin-secret")
    admin = {**headers, "X-Admin-Token": "admin-secret"}
    resp = client.get("/admin/clock", headers=admin)
    assert resp.status_code == 200
    assert resp.json()["room_id"]


def test_legacy_compatibility_switch_can_disable_enforcement(auth_env, monkeypatch):
    client, headers, _ = auth_env
    monkeypatch.setenv("IF_AUTH_REQUIRED", "0")
    # Legacy single-user/local deployments keep the old actor-id API when the
    # explicit compatibility switch is set.
    assert client.get(f"/news/inbox/{ALICE}", headers=headers).status_code == 200
