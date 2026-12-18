"""Formal onboarding funding / caste / auth boundary (设计 24 §二.3).

Server-authoritative rules verified against the real FastAPI app with strict
player-token auth (``IF_AUTH_REQUIRED=1`` + real ``/auth/claim`` tokens):

* default room = server-side weighted draw (0.1 ELITE / 0.3 MIDDLE / 0.6
  WORKING); client-supplied ``caste_id`` and ``initial_cash`` are rejected 400;
* rooms may configure allowed castes / weights, and ``onboarding_mode="choose"``
  lets the client pick only from server-approved castes;
* explicit funding is only accepted via the controlled test flag
  ``IF_ONBOARDING_TEST_FUNDING=1`` or an admin token, and never tops up an
  existing account;
* first-time onboarding is public, but an existing account's snapshot may only
  be fetched with a valid same-actor token for this room (anonymous/cross-room/
  other-player tokens -> 401/403, never assets);
* repeats / concurrent first-time requests grant exactly once; reconnects keep
  the account, caste and token; ``/rooms/join`` reveals no balance and creates
  nothing; ``GET /players/{id}/account`` is read-only;
* ``/debug/create_player`` and existing caste configs remain available.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import api, room_engine
from ifrontier.app.main import app
from ifrontier.app.room_meta import RoomGameSettings, create_or_update_room_meta
from ifrontier.domain.players import caste as caste_rules
from ifrontier.infra.sqlite import db, schema
from ifrontier.infra.sqlite.db import close_room_connections, get_connection
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services.auth import issue_token

ADMIN_TOKEN = "onboarding-admin-token"
TEST_ENV_FLAG = "IF_ONBOARDING_TEST_FUNDING"


@pytest.fixture
def env(tmp_path, monkeypatch):
    room = f"onboard-a-{uuid4().hex[:8]}"
    room2 = f"onboard-b-{uuid4().hex[:8]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(tmp_path / "global_studio.db"))
    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"onboard-secret-{uuid4().hex}")
    monkeypatch.setenv("IF_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.delenv("IF_AUTH_TTL_SECONDS", raising=False)
    monkeypatch.delenv(TEST_ENV_FLAG, raising=False)

    async def _no_warmup(*args, **kwargs):
        return None

    monkeypatch.setattr(api, "_warm_player_bootstrap_data", _no_warmup)

    for rid in (room, room2):
        token = db.room_id_var.set(rid)
        try:
            schema.init_schema()
            create_or_update_room_meta(rid, "host", name=rid)
        finally:
            db.room_id_var.reset(token)

    client = TestClient(app)

    def post(rid: str, path: str, body: dict, headers: dict | None = None, *, raw: bytes | None = None):
        merged = {"X-Room-Id": rid}
        if headers:
            merged.update(headers)
        if raw is not None:
            merged["Content-Type"] = "application/json"
            return client.post(path, content=raw, headers=merged)
        return client.post(path, json=body, headers=merged)

    def get(rid: str, path: str, headers: dict | None = None):
        merged = {"X-Room-Id": rid}
        if headers:
            merged.update(headers)
        return client.get(path, headers=merged)

    def bootstrap(rid: str, body: dict, headers: dict | None = None):
        return post(rid, "/players/bootstrap", body, headers=headers)

    def claim(rid: str, actor: str, *, token: str | None = None):
        headers = {"X-Player-Token": token} if token else None
        return post(rid, "/auth/claim", {"actor_id": actor}, headers=headers)

    def auth_headers(rid: str, actor: str) -> dict[str, str]:
        resp = claim(rid, actor)
        assert resp.status_code == 200, resp.text
        return {"X-Player-Token": resp.json()["token"]}

    def query(rid: str, sql: str, params: tuple = ()) -> list[dict]:
        token = db.room_id_var.set(rid)
        try:
            return [dict(r) for r in get_connection().execute(sql, params).fetchall()]
        finally:
            db.room_id_var.reset(token)

    def count(rid: str, sql: str, params: tuple = ()) -> int:
        rows = query(rid, sql, params)
        return int(next(iter(rows[0].values()))) if rows else 0

    def snapshot(rid: str, account_id: str):
        token = db.room_id_var.set(rid)
        try:
            return get_snapshot(account_id)
        finally:
            db.room_id_var.reset(token)

    def set_settings(rid: str, **fields) -> None:
        create_or_update_room_meta(
            rid,
            "host",
            name=rid,
            game_settings=RoomGameSettings(**fields),
        )

    try:
        yield SimpleNamespace(
            client=client,
            room=room,
            room2=room2,
            tmp_path=tmp_path,
            post=post,
            get=get,
            bootstrap=bootstrap,
            claim=claim,
            auth_headers=auth_headers,
            query=query,
            count=count,
            snapshot=snapshot,
            set_settings=set_settings,
            admin_headers={"X-Admin-Token": ADMIN_TOKEN},
        )
    finally:
        try:
            client.close()
        except Exception:
            pass


def _seq_rng(monkeypatch, values):
    it = iter(values)

    def _next() -> float:
        try:
            return float(next(it))
        except StopIteration:
            return 0.999

    monkeypatch.setattr(caste_rules, "_random_unit", _next)


def _accounts(env, table: str = "accounts") -> list[dict]:
    return env.query(env.room, f"SELECT * FROM {table} ORDER BY rowid ASC")


# ---------------------------------------------------------------------------
# 1. Default server-side weighted draw and server-owned funding
# ---------------------------------------------------------------------------


def test_default_formal_room_draws_server_side_caste_and_funds(env, monkeypatch) -> None:
    assert caste_rules.DEFAULT_ONBOARDING_WEIGHTS == {
        "ELITE": 0.1,
        "MIDDLE": 0.3,
        "WORKING": 0.6,
    }
    assert abs(sum(caste_rules.DEFAULT_ONBOARDING_WEIGHTS.values()) - 1.0) < 1e-12
    _seq_rng(monkeypatch, [0.05, 0.2, 0.7, 0.0, 0.999])
    baseline_accounts = env.count(env.room, "SELECT COUNT(*) AS n FROM accounts")

    expected = {
        "p-elite": ("ELITE", 1_000_000.0),
        "p-middle": ("MIDDLE", 200_000.0),
        "p-working": ("WORKING", 50_000.0),
    }
    bodies = {}
    for player_id, (caste, cash) in expected.items():
        resp = env.bootstrap(env.room, {"player_id": player_id})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        bodies[player_id] = data
        assert data["account_id"] == f"user:{player_id}"
        assert data["caste_id"] == caste
        assert data["cash"] == pytest.approx(cash)
        assert data["positions"] == {}
        snap = env.snapshot(env.room, f"user:{player_id}")
        assert snap.caste_id == caste and snap.cash == pytest.approx(cash)

    assert env.count(env.room, "SELECT COUNT(*) AS n FROM accounts") == baseline_accounts + 3

    # /rooms/join is a status/caste probe only: no cash or positions leak.
    join = env.post(env.room, "/rooms/join", {"player_id": "p-elite"})
    assert join.status_code == 200, join.text
    jdata = join.json()
    assert jdata["status"] == "already_onboarded"
    assert jdata["caste_id"] == "ELITE"
    assert set(jdata.keys()) == {"status", "caste_id"}
    assert "1000000" not in join.text and "1000000.0" not in join.text

    # The real balance is visible only to the authenticated owner.
    h_alice = env.auth_headers(env.room, "p-elite")
    acct = env.get(env.room, "/players/p-elite/account", h_alice)
    assert acct.status_code == 200, acct.text
    assert acct.json()["cash"] == pytest.approx(1_000_000.0)
    assert acct.json()["caste_id"] == "ELITE"
    assert env.get(env.room, "/players/p-elite/account").status_code == 401
    h_bob = env.auth_headers(env.room, "p-middle")
    assert env.get(env.room, "/players/p-elite/account", h_bob).status_code == 403
    assert env.get(env.room, "/players/p-elite/account", {"X-Player-Token": issue_token("ghost", env.room)}).status_code == 403

    # A second bootstrap without a token for an existing actor is rejected and
    # leaks neither cash nor caste.
    anon = env.bootstrap(env.room, {"player_id": "p-elite"})
    assert anon.status_code == 401, anon.text
    assert "ELITE" not in anon.text and "1000000" not in anon.text
    # Replaying with a token returns the same snapshot, with no extra assets.
    repeat = env.bootstrap(env.room, {"player_id": "p-elite"}, headers=h_alice)
    assert repeat.status_code == 200 and repeat.json() == bodies["p-elite"]
    assert env.snapshot(env.room, "user:p-elite").cash == pytest.approx(1_000_000.0)

    # /rooms/join never creates accounts.
    before_accounts = env.count(env.room, "SELECT COUNT(*) AS n FROM accounts")
    missing_join = env.post(env.room, "/rooms/join", {"player_id": "ghost"})
    assert missing_join.status_code == 200, missing_join.text
    assert missing_join.json()["status"] == "needs_onboarding"
    assert missing_join.json()["caste_id"] is None
    assert set(missing_join.json().keys()) == {"status", "caste_id"}
    assert env.count(env.room, "SELECT COUNT(*) AS n FROM accounts") == before_accounts


def test_draw_interval_boundaries_and_restricted_defaults(env) -> None:
    # [0, 0.1) ELITE, [0.1, 0.4) MIDDLE, [0.4, 1.0] WORKING.
    cases = [
        (0.0, "ELITE"),
        (0.099999, "ELITE"),
        (0.1, "MIDDLE"),
        (0.399999, "MIDDLE"),
        (0.4, "WORKING"),
        (0.999999, "WORKING"),
        (1.0, "WORKING"),
    ]
    for value, expected in cases:
        cfg = caste_rules.draw_onboarding_caste(rng=lambda v=value: v)
        assert cfg.caste_id == expected, (value, cfg)
    # Restricting allowed castes restricts the draw and renormalizes default
    # weights over the allowed subset.
    for value, expected in ((0.0, "MIDDLE"), (0.333, "MIDDLE"), (0.334, "WORKING"), (0.99, "WORKING")):
        cfg = caste_rules.draw_onboarding_caste(
            allowed_castes=["MIDDLE", "WORKING"], rng=lambda v=value: v
        )
        assert cfg.caste_id == expected, (value, cfg)
    # Zero-weight allowed caste can never be drawn.
    for value in (0.0, 0.25, 0.5, 0.999):
        cfg = caste_rules.draw_onboarding_caste(
            allowed_castes=["ELITE", "WORKING"],
            weights={"ELITE": 0.0, "WORKING": 1.0},
            rng=lambda v=value: v,
        )
        assert cfg.caste_id == "WORKING"

    # Default room policy itself is draw mode with all three default castes.
    mode, allowed, weights = caste_rules.resolve_onboarding_policy()
    assert mode == "draw"
    assert allowed == ("ELITE", "MIDDLE", "WORKING")
    assert weights == {"ELITE": 0.1, "MIDDLE": 0.3, "WORKING": 0.6}


# ---------------------------------------------------------------------------
# 2. Formal mode refuses client funding / caste and bad requests
# ---------------------------------------------------------------------------


def test_formal_bootstrap_rejects_client_caste_and_funding(env, monkeypatch) -> None:
    _seq_rng(monkeypatch, [0.05])
    baseline_accounts = env.count(env.room, "SELECT COUNT(*) AS n FROM accounts")
    rejected = [
        {"player_id": "cheat-caste", "caste_id": "ELITE"},
        {"player_id": "cheat-caste2", "caste_id": "WORKING"},
        {"player_id": "cheat-cash", "initial_cash": 9_999_999.0},
        {"player_id": "cheat-both", "caste_id": "WORKING", "initial_cash": 1.0},
        {"player_id": "cheat-zero", "initial_cash": 0.0},
        {"player_id": "cheat-neg", "initial_cash": -1.0},
        {"player_id": "cheat-unknown", "caste_id": "KING"},
    ]
    for body in rejected:
        resp = env.bootstrap(env.room, body)
        assert resp.status_code == 400, (body, resp.text)
        assert env.count(
            env.room,
            "SELECT COUNT(*) AS n FROM accounts WHERE account_id = ?",
            (f"user:{body['player_id']}",),
        ) == 0
    # Non-finite explicit funding is also a clear 400 (raw JSON inf literal).
    inf_resp = env.post(
        env.room,
        "/players/bootstrap",
        {},
        raw=b'{"player_id":"cheat-inf","initial_cash":1e309}',
    )
    assert inf_resp.status_code == 400, inf_resp.text

    # Bad player ids never create accounts.
    for bad_id in ("", "   ", "user:", "alice bob", "a/b", "a\\b", "x" * 200):
        resp = env.bootstrap(env.room, {"player_id": bad_id})
        assert resp.status_code == 400, (bad_id, resp.text)
    # Reserved/system identities are rejected (403) and never minted.
    for reserved in (
        "system", "user:system", "gm", "user:gm", "gm:audit", "bot:miner", "author",
    ):
        resp = env.bootstrap(env.room, {"player_id": reserved})
        assert resp.status_code == 403, (reserved, resp.text)
    assert env.count(env.room, "SELECT COUNT(*) AS n FROM accounts") == baseline_accounts

    # A plain anonymous first-time request still works via server draw.
    ok = env.bootstrap(env.room, {"player_id": "honest"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["caste_id"] == "ELITE"
    assert ok.json()["cash"] == pytest.approx(1_000_000.0)
    assert env.count(env.room, "SELECT COUNT(*) AS n FROM accounts") == baseline_accounts + 1

    # Existing account + valid token: explicit fields are refused, plain repeat
    # is idempotent, and no assets change.
    h = env.auth_headers(env.room, "honest")
    for body in (
        {"player_id": "honest", "caste_id": "WORKING"},
        {"player_id": "honest", "initial_cash": 5.0},
        {"player_id": "honest", "caste_id": "ELITE", "initial_cash": 0.0},
    ):
        resp = env.bootstrap(env.room, body, headers=h)
        assert resp.status_code == 400, (body, resp.text)
    assert env.snapshot(env.room, "user:honest").cash == pytest.approx(1_000_000.0)
    assert env.bootstrap(env.room, {"player_id": "honest"}, headers=h).status_code == 200


# ---------------------------------------------------------------------------
# 3. Optional room "choose" mode, allowed castes and weights
# ---------------------------------------------------------------------------


def test_choose_mode_allows_only_server_approved_castes(env, monkeypatch) -> None:
    env.set_settings(
        env.room,
        onboarding_mode="choose",
        onboarding_allowed_castes=["WORKING", "MIDDLE"],
        onboarding_caste_weights={"MIDDLE": 0.25, "WORKING": 0.75},
    )
    # Client chooses an approved caste -> that caste's real config.
    choose = env.bootstrap(env.room, {"player_id": "chooser", "caste_id": "MIDDLE"})
    assert choose.status_code == 200, choose.text
    assert choose.json()["caste_id"] == "MIDDLE"
    assert choose.json()["cash"] == pytest.approx(200_000.0)

    # Client may not pick a disallowed or unknown caste.
    for body, pid in (
        ({"player_id": "over", "caste_id": "ELITE"}, "over"),
        ({"player_id": "alien", "caste_id": "KING"}, "alien"),
        ({"player_id": "over-cash", "caste_id": "MIDDLE", "initial_cash": 1.0}, "over-cash"),
    ):
        resp = env.bootstrap(env.room, body)
        assert resp.status_code == 400, (body, resp.text)
        assert env.count(
            env.room,
            "SELECT COUNT(*) AS n FROM accounts WHERE account_id = ?",
            (f"user:{pid}",),
        ) == 0

    # Omitting caste still draws server-side inside the allowed set/weights:
    # allowed order [WORKING, MIDDLE] => WORKING [0, .75), MIDDLE [.75, 1].
    _seq_rng(monkeypatch, [0.10, 0.80])
    d1 = env.bootstrap(env.room, {"player_id": "draw-w"})
    d2 = env.bootstrap(env.room, {"player_id": "draw-m"})
    assert d1.json()["caste_id"] == "WORKING" and d1.json()["cash"] == pytest.approx(50_000.0)
    assert d2.json()["caste_id"] == "MIDDLE" and d2.json()["cash"] == pytest.approx(200_000.0)

    # Caste is immutable after onboarding: a token-holder cannot switch castes.
    h = env.auth_headers(env.room, "chooser")
    switch = env.bootstrap(env.room, {"player_id": "chooser", "caste_id": "WORKING"}, headers=h)
    assert switch.status_code == 400, switch.text
    # Same-caste repeat remains idempotent and grants nothing new.
    same = env.bootstrap(env.room, {"player_id": "chooser", "caste_id": "MIDDLE"}, headers=h)
    assert same.status_code == 200 and same.json() == choose.json()
    assert env.snapshot(env.room, "user:chooser").cash == pytest.approx(200_000.0)


def test_room_onboarding_settings_validation(env) -> None:
    # Valid configurations normalize ids/keys.
    s = RoomGameSettings(
        onboarding_mode="CHOOSE",
        onboarding_allowed_castes=["working", "elite"],
        onboarding_caste_weights={"ELITE": 0.25, "WORKING": 0.75},
    )
    assert s.onboarding_mode == "choose"
    assert s.onboarding_allowed_castes == ["WORKING", "ELITE"]
    assert s.onboarding_caste_weights == {"ELITE": 0.25, "WORKING": 0.75}

    invalid_kwargs = [
        {"onboarding_mode": "lottery"},
        {"onboarding_mode": "choose"},  # choose requires allowed castes
        {"onboarding_allowed_castes": []},
        {"onboarding_allowed_castes": ["ELITE", "KING"]},
        {"onboarding_caste_weights": {"KING": 1.0}},
        {"onboarding_caste_weights": {"ELITE": -0.1}},
        {"onboarding_caste_weights": {"ELITE": 0.0}},
        {"onboarding_allowed_castes": ["WORKING"], "onboarding_caste_weights": {"ELITE": 1.0}},
        {"onboarding_allowed_castes": ["ELITE"], "onboarding_caste_weights": {"ELITE": 0.0}},
    ]
    for kwargs in invalid_kwargs:
        with pytest.raises(ValueError):
            RoomGameSettings(**kwargs)

    # Allowed castes without explicit weights restrict and renormalize defaults.
    limited = RoomGameSettings(onboarding_allowed_castes=["MIDDLE", "WORKING"])
    assert limited.onboarding_allowed_castes == ["MIDDLE", "WORKING"]
    mode, allowed, weights = caste_rules.resolve_onboarding_policy(
        mode=limited.onboarding_mode,
        allowed_castes=limited.onboarding_allowed_castes,
        weights=limited.onboarding_caste_weights,
    )
    assert mode == "draw" and allowed == ("MIDDLE", "WORKING")
    assert weights == {"MIDDLE": 0.3, "WORKING": 0.6}

    # Persisted room settings take effect for onboarding (single-caste room).
    env.set_settings(env.room, onboarding_allowed_castes=["WORKING"])
    resp = env.bootstrap(env.room, {"player_id": "only-working"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["caste_id"] == "WORKING"
    assert resp.json()["cash"] == pytest.approx(50_000.0)


# ---------------------------------------------------------------------------
# 4. Controlled test funding / admin override (never an upgrade or top-up)
# ---------------------------------------------------------------------------


def test_controlled_test_funding_and_admin_override(env, monkeypatch) -> None:
    _seq_rng(monkeypatch, [0.2, 0.2, 0.2, 0.2])  # default draw -> MIDDLE

    # Admin token (trusted path) allows explicit funding without the env flag.
    admin = env.bootstrap(
        env.room,
        {"player_id": "fund-admin", "initial_cash": 7_777.0},
        headers=env.admin_headers,
    )
    assert admin.status_code == 200, admin.text
    assert admin.json()["cash"] == pytest.approx(7_777.0)
    assert admin.json()["caste_id"] == "MIDDLE"
    # Wrong admin token does not unlock funding.
    bad_admin = env.bootstrap(
        env.room,
        {"player_id": "fund-badadmin", "initial_cash": 10.0},
        headers={"X-Admin-Token": "wrong-token"},
    )
    assert bad_admin.status_code == 400, bad_admin.text
    assert env.count(
        env.room, "SELECT COUNT(*) AS n FROM accounts WHERE account_id = ?", ("user:fund-badadmin",)
    ) == 0

    # Controlled test flag allows explicit funding in test fixtures.
    monkeypatch.setenv(TEST_ENV_FLAG, "1")
    funded = env.bootstrap(env.room, {"player_id": "fund-test", "initial_cash": 12_345.0})
    assert funded.status_code == 200, funded.text
    assert funded.json()["cash"] == pytest.approx(12_345.0)
    assert funded.json()["caste_id"] == "MIDDLE"
    # Even with the controlled flag, formal draw rooms still refuse client caste.
    refused_caste = env.bootstrap(
        env.room,
        {"player_id": "fund-caste", "caste_id": "ELITE", "initial_cash": 10.0},
    )
    assert refused_caste.status_code == 400, refused_caste.text
    # Invalid explicit amounts are rejected.
    neg = env.bootstrap(env.room, {"player_id": "fund-invalid", "initial_cash": -1.0})
    assert neg.status_code == 400, neg.text
    for raw_body in (
        b'{"player_id":"fund-nan","initial_cash":NaN}',
        b'{"player_id":"fund-inf","initial_cash":Infinity}',
        b'{"player_id":"fund-huge","initial_cash":1e309}',
    ):
        resp = env.post(env.room, "/players/bootstrap", {}, raw=raw_body)
        assert resp.status_code == 400, (raw_body, resp.text)
    assert env.count(
        env.room,
        "SELECT COUNT(*) AS n FROM accounts WHERE account_id IN (?, ?, ?)",
        ("user:fund-invalid", "user:fund-nan", "user:fund-inf"),
    ) == 0
    # Repeat with a different controlled amount never tops up.
    repeat = env.bootstrap(env.room, {"player_id": "fund-test", "initial_cash": 99_999.0})
    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["cash"] == pytest.approx(12_345.0)
    assert env.snapshot(env.room, "user:fund-test").cash == pytest.approx(12_345.0)

    # Flag values other than 1/true/yes/on do not unlock funding.
    for falsy in ("0", "false", "off", ""):
        monkeypatch.setenv(TEST_ENV_FLAG, falsy)
        resp = env.bootstrap(
            env.room, {"player_id": f"falsy-{falsy or 'empty'}", "initial_cash": 5.0}
        )
        assert resp.status_code == 400, (falsy, resp.text)
    monkeypatch.delenv(TEST_ENV_FLAG, raising=False)

    # Token-holder repeats in formal mode cannot inject funding either.
    h = env.auth_headers(env.room, "fund-admin")
    topup = env.bootstrap(
        env.room, {"player_id": "fund-admin", "initial_cash": 1.0}, headers=h
    )
    assert topup.status_code == 400, topup.text
    assert env.snapshot(env.room, "user:fund-admin").cash == pytest.approx(7_777.0)
    plain = env.bootstrap(env.room, {"player_id": "fund-admin"}, headers=h)
    assert plain.status_code == 200 and plain.json()["cash"] == pytest.approx(7_777.0)

    # Controlled funding + choose mode may combine an approved caste with
    # explicit test cash (still only via the controlled flag).
    env.set_settings(
        env.room2,
        onboarding_mode="choose",
        onboarding_allowed_castes=["MIDDLE"],
    )
    monkeypatch.setenv(TEST_ENV_FLAG, "1")
    combo = env.bootstrap(
        env.room2,
        {"player_id": "fund-choose", "caste_id": "MIDDLE", "initial_cash": 555.0},
    )
    assert combo.status_code == 200, combo.text
    assert combo.json()["caste_id"] == "MIDDLE"
    assert combo.json()["cash"] == pytest.approx(555.0)


# ---------------------------------------------------------------------------
# 5. Existing-account auth, cross-room isolation and read-only probes
# ---------------------------------------------------------------------------


def test_existing_bootstrap_requires_same_actor_room_token(env) -> None:
    env.set_settings(env.room, onboarding_allowed_castes=["ELITE"])
    env.set_settings(env.room2, onboarding_allowed_castes=["WORKING"])

    first_a = env.bootstrap(env.room, {"player_id": "alice"})
    assert first_a.status_code == 200, first_a.text
    assert first_a.json()["caste_id"] == "ELITE"
    assert first_a.json()["cash"] == pytest.approx(1_000_000.0)
    first_b = env.bootstrap(env.room2, {"player_id": "alice"})
    assert first_b.status_code == 200, first_b.text
    assert first_b.json()["caste_id"] == "WORKING"
    assert first_b.json()["cash"] == pytest.approx(50_000.0)

    # Anonymous replay of an existing account is rejected before any field
    # validation and never reveals balance/caste.
    for body in (
        {"player_id": "alice"},
        {"player_id": "alice", "caste_id": "WORKING"},
        {"player_id": "alice", "initial_cash": 1.0},
    ):
        resp = env.bootstrap(env.room, body)
        assert resp.status_code == 401, (body, resp.text)
        assert "1000000" not in resp.text and "ELITE" not in resp.text

    # First claim in both rooms gives distinct room-bound tokens.
    token_a = env.claim(env.room, "alice")
    assert token_a.status_code == 200, token_a.text
    token_a = token_a.json()["token"]
    token_b = env.claim(env.room2, "alice")
    assert token_b.status_code == 200, token_b.text
    token_b = token_b.json()["token"]
    assert token_a != token_b
    h_a = {"X-Player-Token": token_a}
    h_b = {"X-Player-Token": token_b}

    # Own token: replay returns the same snapshot and never doubles assets.
    rep_a = env.bootstrap(env.room, {"player_id": "alice"}, headers=h_a)
    assert rep_a.status_code == 200 and rep_a.json() == first_a.json()
    rep_b = env.bootstrap(env.room2, {"player_id": "alice"}, headers=h_b)
    assert rep_b.status_code == 200 and rep_b.json() == first_b.json()
    assert env.snapshot(env.room, "user:alice").cash == pytest.approx(1_000_000.0)
    assert env.snapshot(env.room2, "user:alice").cash == pytest.approx(50_000.0)

    # Cross-room tokens are rejected on existing bootstrap (401).
    assert env.bootstrap(env.room, {"player_id": "alice"}, headers=h_b).status_code == 401
    assert env.bootstrap(env.room2, {"player_id": "alice"}, headers=h_a).status_code == 401
    # A valid token for another actor in the same room is 403.
    bob = env.bootstrap(env.room, {"player_id": "bob"})
    assert bob.status_code == 200, bob.text
    bob_token = env.claim(env.room, "bob").json()["token"]
    assert env.bootstrap(
        env.room, {"player_id": "alice"}, headers={"X-Player-Token": bob_token}
    ).status_code == 403
    assert env.bootstrap(
        env.room, {"player_id": "alice"}, headers={"X-Player-Token": "not-a-token"}
    ).status_code == 401

    # Account view follows the same room/actor isolation.
    acct_a = env.get(env.room, "/players/alice/account", h_a)
    assert acct_a.status_code == 200 and acct_a.json()["cash"] == pytest.approx(1_000_000.0)
    assert env.get(env.room2, "/players/alice/account", h_a).status_code == 401
    assert env.get(env.room, "/players/alice/account", h_b).status_code == 401
    assert env.get(env.room, "/players/alice/account", {"X-Player-Token": bob_token}).status_code == 403
    assert env.get(env.room, "/players/alice/account").status_code == 401
    assert env.get(env.room2, "/players/alice/account", h_b).json()["cash"] == pytest.approx(50_000.0)


def test_join_and_account_are_read_only_for_missing_players(env) -> None:
    room = env.room
    before_accounts = env.count(room, "SELECT COUNT(*) AS n FROM accounts")

    join = env.post(room, "/rooms/join", {"player_id": "ghost"})
    assert join.status_code == 200, join.text
    assert join.json()["status"] == "needs_onboarding"
    assert set(join.json().keys()) == {"status", "caste_id"}
    # Invalid/reserved probes do not create or mutate anything.
    assert env.post(room, "/rooms/join", {"player_id": "gm"}).status_code == 403
    assert env.post(room, "/rooms/join", {"player_id": ""}).status_code == 400

    # A valid signed token for an account-less actor still gets a 404 from the
    # read-only account view (no placeholder account is created).
    ghost_token = issue_token("ghost", room)
    ghost_headers = {"X-Player-Token": ghost_token}
    acct = env.get(room, "/players/ghost/account", ghost_headers)
    assert acct.status_code == 404, acct.text
    assert env.get(room, "/players/user:ghost/account", ghost_headers).status_code == 404
    assert env.get(room, "/players/ghost/account").status_code == 401
    # Claiming an account-less actor fails and creates nothing.
    assert env.claim(room, "ghost").status_code == 404

    assert env.count(room, "SELECT COUNT(*) AS n FROM accounts") == before_accounts


# ---------------------------------------------------------------------------
# 6. Reconnect, concurrent first-time onboarding, legacy/re-entry accounts
# ---------------------------------------------------------------------------


def test_reconnect_keeps_account_token_and_requires_token_on_repeat(env) -> None:
    env.set_settings(env.room, onboarding_allowed_castes=["WORKING"])
    first = env.bootstrap(env.room, {"player_id": "reconn"})
    assert first.status_code == 200, first.text
    assert first.json()["cash"] == pytest.approx(50_000.0)

    # Simulated disconnect immediately after a lost bootstrap response:
    # anonymous repeat is rejected, but the client can claim the unclaimed
    # identity once and continue with a real room token.
    close_room_connections(env.room)
    client2 = TestClient(app)
    try:
        h_room = {"X-Room-Id": env.room}
        assert client2.post(
            "/players/bootstrap", json={"player_id": "reconn"}, headers=h_room
        ).status_code == 401
        claimed = client2.post(
            "/auth/claim", json={"actor_id": "reconn"}, headers=h_room
        )
        assert claimed.status_code == 200, claimed.text
        token = claimed.json()["token"]
        h_auth = {**h_room, "X-Player-Token": token}
        again = client2.post(
            "/players/bootstrap", json={"player_id": "reconn"}, headers=h_auth
        )
        assert again.status_code == 200 and again.json() == first.json()
        acct = client2.get("/players/reconn/account", headers=h_auth)
        assert acct.status_code == 200 and acct.json()["cash"] == pytest.approx(50_000.0)

        # Reconnect again: the persistent room token still works, anonymous
        # repeat still does not, and the token cannot be re-claimed without it.
        close_room_connections(env.room)
        assert client2.post(
            "/players/bootstrap", json={"player_id": "reconn"}, headers=h_room
        ).status_code == 401
        assert client2.post(
            "/auth/claim", json={"actor_id": "reconn"}, headers=h_room
        ).status_code == 403
        after = client2.post(
            "/players/bootstrap", json={"player_id": "reconn"}, headers=h_auth
        )
        assert after.status_code == 200 and after.json() == first.json()
        assert client2.get("/players/reconn/account", headers=h_auth).status_code == 200
    finally:
        client2.close()


def test_concurrent_first_time_bootstrap_grants_once(env, monkeypatch) -> None:
    env.set_settings(env.room, onboarding_allowed_castes=["WORKING"])
    baseline_accounts = env.count(env.room, "SELECT COUNT(*) AS n FROM accounts")

    real_create = api.create_account

    def _slow_create(*args, **kwargs):
        real_create(*args, **kwargs)
        # Keep the onboarding transaction open so a racing request either waits
        # on BEGIN IMMEDIATE (transaction) or sees the existing account.
        time.sleep(0.3)

    monkeypatch.setattr(api, "create_account", _slow_create)
    barrier = threading.Barrier(2)
    results: list[tuple[int, dict] | None] = [None, None]

    def _worker(index: int) -> None:
        client = TestClient(app)
        try:
            barrier.wait(timeout=10)
            resp = client.post(
                "/players/bootstrap",
                json={"player_id": "racer"},
                headers={"X-Room-Id": env.room},
            )
            results[index] = (resp.status_code, resp.json())
        finally:
            client.close()

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(not t.is_alive() for t in threads)
    assert all(r is not None for r in results)
    statuses = [r[0] for r in results]
    # Both in-flight anonymous first-time requests either converge on the
    # single grant (both 200) or the late one is denied as an unauthenticated
    # existing-account replay (401); either way exactly one grant exists.
    assert all(s in {200, 401} for s in statuses), results
    assert 200 in statuses, results
    ok_bodies = [r[1] for r in results if r[0] == 200]
    for body in ok_bodies:
        assert body == ok_bodies[0]
    assert env.count(env.room, "SELECT COUNT(*) AS n FROM accounts") == baseline_accounts + 1
    snap = env.snapshot(env.room, "user:racer")
    assert snap.caste_id == "WORKING"
    assert snap.cash == pytest.approx(50_000.0)

    # Controlled test fixture mode makes repeat concurrency fully idempotent.
    monkeypatch.setenv(TEST_ENV_FLAG, "1")
    barrier2 = threading.Barrier(3)
    controlled: list[tuple[int, dict] | None] = [None, None, None]

    def _controlled_worker(index: int) -> None:
        client = TestClient(app)
        try:
            barrier2.wait(timeout=10)
            resp = client.post(
                "/players/bootstrap",
                json={"player_id": "racer2", "initial_cash": 4_321.0},
                headers={"X-Room-Id": env.room},
            )
            controlled[index] = (resp.status_code, resp.json())
        finally:
            client.close()

    threads = [threading.Thread(target=_controlled_worker, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(r is not None and r[0] == 200 for r in controlled), controlled
    assert all(r[1] == controlled[0][1] for r in controlled)
    assert env.count(env.room, "SELECT COUNT(*) AS n FROM accounts WHERE account_id = ?", ("user:racer2",)) == 1
    assert env.snapshot(env.room, "user:racer2").cash == pytest.approx(4_321.0)


def test_debug_create_and_legacy_reentry_preserve_castes_without_topup(env) -> None:
    # Existing admin/debug creation with a legal caste remains available.
    debug = env.post(
        env.room,
        "/debug/create_player",
        {"player_id": "legacy", "caste_id": "MIDDLE"},
        headers=env.admin_headers,
    )
    # /debug/create_player sits behind admin auth; response is CreatePlayerResponse.
    assert debug.status_code == 200, debug.text
    assert debug.json()["cash"] == pytest.approx(200_000.0)
    h_legacy = env.auth_headers(env.room, "legacy")
    acct = env.get(env.room, "/players/legacy/account", h_legacy)
    assert acct.status_code == 200
    assert acct.json()["caste_id"] == "MIDDLE" and acct.json()["cash"] == pytest.approx(200_000.0)

    # A pre-funded legacy account with no caste gets a server-assigned caste on
    # bootstrap but never extra cash/positions.
    env.set_settings(env.room, onboarding_allowed_castes=["WORKING"])
    debug2 = env.post(
        env.room,
        "/debug/create_player",
        {"player_id": "legacy-nocaste", "initial_cash": 3_000.0},
        headers=env.admin_headers,
    )
    assert debug2.status_code == 200, debug2.text
    h_nc = env.auth_headers(env.room, "legacy-nocaste")
    # Anonymous bootstrap of this existing legacy account is still rejected.
    assert env.bootstrap(env.room, {"player_id": "legacy-nocaste"}).status_code == 401
    assigned = env.bootstrap(env.room, {"player_id": "legacy-nocaste"}, headers=h_nc)
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["caste_id"] == "WORKING"
    assert assigned.json()["cash"] == pytest.approx(3_000.0)
    assert env.snapshot(env.room, "user:legacy-nocaste").cash == pytest.approx(3_000.0)

    # An empty placeholder account (cash 0, no positions, no caste) completes
    # onboarding exactly once under its own token, then never tops up again.
    token = db.room_id_var.set(env.room)
    try:
        create_account("user:placeholder", owner_type="user", initial_cash=0.0)
    finally:
        db.room_id_var.reset(token)
    h_ph = env.auth_headers(env.room, "placeholder")
    first = env.bootstrap(env.room, {"player_id": "placeholder"}, headers=h_ph)
    assert first.status_code == 200 and first.json()["caste_id"] == "WORKING"
    assert first.json()["cash"] == pytest.approx(50_000.0)
    second = env.bootstrap(env.room, {"player_id": "placeholder"}, headers=h_ph)
    assert second.status_code == 200 and second.json() == first.json()
    assert env.snapshot(env.room, "user:placeholder").cash == pytest.approx(50_000.0)
