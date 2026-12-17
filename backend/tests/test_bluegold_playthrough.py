"""Blue-gold playable loop end-to-end (设计/10 §6 H, 设计/09 §2).

This file exercises the *new* playable path from before the private briefs are
delivered: admin starts a fixed-seed blue-gold backlog, a real backup-shipping
right is issued, public tender / private briefs / receipts / result / personal
reviews go through ``NewsService``, deterministic NPC quotes become real
``ContractService`` contracts pre-signed by NPCs, and the blue-gold player signs
and triggers them through the existing HTTP routes with their own session.

No ledger, right, transfer or model call is mocked.  Only the online bot
reaction hook is disabled so a broadcast cannot start an LLM request.  Direct
SQLite helpers read the real room database; business-key comparisons ignore
random contract/news UUIDs as 设计/09 §2.5 asks.

Run with the documented environment::

    PYTHONPATH=<shim>;backend/src PYTEST_DEBUG_TEMPROOT=<writable>
    pytest -p no:cacheprovider tests/test_bluegold_playthrough.py

Branches covered:
- B1: bank pays both fees (info 1 万 at delivery, shipping 2 万 at closing),
  logistics transfers the backup slot, closing is atomic cash+right, paper
  table increments are +6 / -1 / +2 / +1 万;
- B3: only the visible day-2 ordinary-customer offer changes (1 万 -> 3.5 万);
  logistics refuses and sells externally, bank refuses to lend, project fails,
  old-business loss 4 万 is settled externally and is not bluegold's debt;
- C: both slots are withdrawn; the already-paid information trade stands, no
  conditional shipping fee or loan is charged, no fictitious closing;
- deadline expiry and insufficient-bank-funds both default the closing
  contract atomically (zero cash / right movement, no half payment);
- unsigned offers create no debt and no ghost right.
"""

from __future__ import annotations

import json
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import api, room_engine, room_meta as room_meta_module
from ifrontier.app.api import assert_player_can_act
from ifrontier.app.main import app
from ifrontier.app.ws import hub
from ifrontier.infra.sqlite import db, news as news_db, schema
from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.db import get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.infra.sqlite.rights import list_right_events
from ifrontier.services import rights as rights_service
from ifrontier.services.account_authority import account_controller_actors
from ifrontier.services.bluegold import (
    ACTORS,
    CURRENCY,
    DEFAULT_CUSTOMER_OFFER,
    EXTERNAL_INITIAL,
    ISSUER_ID,
    LOAN_PRINCIPAL,
    LOAN_REPAYMENT,
    NEXT_DAY_INFLOW,
    OLD_PROJECT_LOSS,
    PERSONAL_INITIAL,
    PROJECT_ACCOUNTS,
    PROJECT_INITIAL,
    PUBLIC_NOTICE_B,
    PUBLIC_NOTICE_C,
    PUBLIC_RESULT_FAILURE_B,
    PUBLIC_RESULT_FAILURE_C,
    PUBLIC_RESULT_SUCCESS,
    REPAYMENT_ACCOUNT,
    SCENARIO_SEED,
    SELLER_ACCOUNT,
    SELLER_PRICE,
    SHIPPING_FEE,
    SLOT_HOLDER,
    TENDER_TEXT,
    BlueGoldScenarioService,
    brief_marker,
    credits,
    offer_marker,
    slot_credential_id,
    warning_marker,
)
from ifrontier.services.contracts import ContractService

ADMIN_TOKEN = "bluegold-admin-test-token"
SLOT_ID = slot_credential_id(SCENARIO_SEED)
SLOT_SUBJECT = f"voyage:bg:{SCENARIO_SEED}:backup"
SEED = SCENARIO_SEED

D1 = "2026-12-16T09:00:00+00:00"
D2_12 = "2026-12-17T12:00:00+00:00"
D2_15 = "2026-12-17T15:00:00+00:00"
DEADLINE = "2026-12-17T16:00:00+00:00"
D3_12 = "2026-12-18T12:00:00+00:00"

SCENARIO_ACCOUNTS = [*PROJECT_INITIAL, *EXTERNAL_INITIAL]
PERSONAL_ACCOUNTS = list(ACTORS.values())
ALL_ROLES = ("bluegold", "bank", "logistics", "broker", "observer")
MARKERS = {
    "bluegold": brief_marker(SEED, "bluegold"),
    "bank": brief_marker(SEED, "bank"),
    "logistics": brief_marker(SEED, "logistics"),
    "broker": brief_marker(SEED, "broker"),
    "warning": warning_marker(SEED),
    "offer": offer_marker(SEED),
}
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _normalize_ids(value):
    """Replace random UUIDs so deterministic replays can be compared."""
    if isinstance(value, str):
        return UUID_RE.sub("<id>", value)
    if isinstance(value, list):
        return [_normalize_ids(item) for item in value]
    if isinstance(value, dict):
        return {key: _normalize_ids(item) for key, item in value.items()}
    return value


def _cash(account_id: str) -> float:
    return float(get_snapshot(account_id).cash)


def _init_room_data() -> None:
    schema.init_schema()
    create_account("user:observer", owner_type="user", initial_cash=PERSONAL_INITIAL)
    news_db.create_user("user:observer")


@pytest.fixture
def env(tmp_path, monkeypatch):
    base = tmp_path / "bluegold-rooms"
    base.mkdir(parents=True, exist_ok=True)
    room1 = f"bg-{uuid4().hex[:10]}"

    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"bluegold-playthrough-{uuid4().hex}")
    monkeypatch.setenv("IF_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.delenv("IF_AUTH_TTL_SECONDS", raising=False)
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "false")
    monkeypatch.setenv("IF_GAME_NOW_UTC", D1)
    for key in (
        "IF_GAME_EPOCH_UTC",
        "IF_SECONDS_PER_GAME_DAY",
        "IF_GAME_TIME_SPEED_MULTIPLIER",
        "IF_TRADING_RATIO",
        "IF_CLOSING_BUFFER_RATIO",
        "IF_HOLIDAY_EVERY_DAYS",
        "IF_HOLIDAY_LENGTH_DAYS",
        "IF_GAME_TIME_PAUSED",
        "IF_GAME_CLOCK_ANCHOR_REAL_UTC",
        "IF_GAME_CLOCK_ANCHOR_LOGICAL_UTC",
        "IF_GAME_CLOCK_ANCHOR_SPEED_MULTIPLIER",
    ):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setattr(db, "_get_db_path", lambda rid: base / f"{rid}.db")
    monkeypatch.setattr(room_meta_module, "get_room_meta_path", lambda rid: base / f"{rid}-meta.json")
    monkeypatch.setattr(room_meta_module, "get_rooms_dir", lambda: base)
    monkeypatch.setattr(room_meta_module, "get_legacy_db_path", lambda: base / "legacy.db")
    # Keep the HTTP room engine out of this process; DB access is via room_id_var.
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    # No online model may run from a broadcast in this test.
    monkeypatch.setattr(api._commonbot_emergency_runner, "maybe_react", lambda **kw: [])

    rooms = [room1]
    tokens: dict[tuple[str, str], str] = {}
    client = TestClient(app)
    token = room_id_var.set(room1)
    _init_room_data()

    def _room(room: str) -> str:
        return room or room1

    def use_room(room: str | None = None):
        @contextmanager
        def _ctx():
            t = room_id_var.set(_room(room))
            try:
                yield
            finally:
                room_id_var.reset(t)

        return _ctx()

    def new_room() -> str:
        room = f"bg-{len(rooms) + 1}-{uuid4().hex[:10]}"
        rooms.append(room)
        with use_room(room):
            _init_room_data()
        return room

    def set_time(iso: str) -> None:
        monkeypatch.setenv("IF_GAME_NOW_UTC", iso)

    def claim(actor: str, room: str | None = None) -> str:
        rid = _room(room)
        key = (rid, actor)
        if key not in tokens:
            resp = client.post("/auth/claim", json={"actor_id": actor}, headers={"X-Room-Id": rid})
            assert resp.status_code == 200, resp.text
            tokens[key] = resp.json()["token"]
        return tokens[key]

    def player_headers(actor: str, room: str | None = None) -> dict[str, str]:
        return {"X-Room-Id": _room(room), "X-Player-Token": claim(actor, room)}

    def admin_headers(room: str | None = None) -> dict[str, str]:
        return {"X-Room-Id": _room(room), "X-Admin-Token": ADMIN_TOKEN}

    def admin_get(path: str, room: str | None = None, **kwargs):
        return client.get(path, headers=admin_headers(room), **kwargs)

    def admin_post(path: str, room: str | None = None, json_body=None):
        return client.post(path, headers=admin_headers(room), json=json_body)

    def start(room: str | None = None, **kwargs):
        resp = admin_post("/admin/bluegold/start", room, kwargs or {})
        assert resp.status_code == 200, resp.text
        return resp.json()

    def resolve(room: str | None = None):
        resp = admin_post("/admin/bluegold/resolve", room)
        assert resp.status_code == 200, resp.text
        return resp.json()

    def next_day(room: str | None = None):
        resp = admin_post("/admin/bluegold/next-day", room)
        assert resp.status_code == 200, resp.text
        return resp.json()

    def state(room: str | None = None):
        resp = admin_get("/admin/bluegold/state", room)
        assert resp.status_code == 200, resp.text
        return resp.json()

    def public_feed(room: str | None = None):
        resp = client.get(
            "/news/public/feed", params={"limit": 100}, headers={"X-Room-Id": _room(room)}
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["items"]

    def chronicle(room: str | None = None):
        resp = client.get("/bluegold/chronicle", headers={"X-Room-Id": _room(room)})
        assert resp.status_code == 200, resp.text
        return resp.json()

    def inbox(actor: str, room: str | None = None):
        resp = client.get(
            f"/news/inbox/{actor}",
            params={"limit": 100},
            headers=player_headers(actor, room),
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["items"]

    def player_contracts(actor: str, room: str | None = None):
        resp = client.get(
            "/contracts/list",
            params={"actor_id": actor, "limit": 100},
            headers=player_headers(actor, room),
        )
        assert resp.status_code == 200, resp.text
        return resp.json()["items"]

    def rebuild_client() -> TestClient:
        nonlocal client
        try:
            client.close()
        except Exception:
            pass
        for rid in list(tokens.keys()):
            db.close_connection(rid[0])
        client = TestClient(app)
        env_obj.client = client
        return client

    env_obj = SimpleNamespace(
        room=room1,
        rooms=rooms,
        base=base,
        client=client,
        use_room=use_room,
        new_room=new_room,
        set_time=set_time,
        claim=claim,
        player_headers=player_headers,
        admin_headers=admin_headers,
        admin_get=admin_get,
        admin_post=admin_post,
        start=start,
        resolve=resolve,
        next_day=next_day,
        state=state,
        public_feed=public_feed,
        chronicle=chronicle,
        inbox=inbox,
        player_contracts=player_contracts,
        rebuild_client=rebuild_client,
    )
    try:
        yield env_obj
    finally:
        try:
            client.close()
        except Exception:
            pass
        for rid in rooms:
            for key in list(hub._channels):
                if key.startswith(f"room:{rid}:"):
                    hub._channels.pop(key, None)
            db.close_connection(rid)
        db.room_id_var.reset(token)


# -- player actions through the existing HTTP routes -----------------------


def _post(env, room, path, actor, payload):
    return env.client.post(path, headers=env.player_headers(actor, room), json=payload)


def _sign(env, room, cid, actor="user:bluegold"):
    resp = _post(env, room, f"/contracts/{cid}/sign", actor, {"signer": actor})
    assert resp.status_code == 200, resp.text
    return resp


def _activate(env, room, cid, actor="user:bluegold"):
    resp = _post(env, room, f"/contracts/{cid}/activate", actor, {"actor_id": actor})
    assert resp.status_code == 200, resp.text
    return resp


def _run(env, room, cid, actor="user:bluegold"):
    resp = _post(env, room, f"/contracts/{cid}/run_rules", actor, {"actor_id": actor})
    assert resp.status_code == 200, resp.text
    return resp


def _sign_activate(env, room, cid, actor="user:bluegold"):
    _sign(env, room, cid, actor)
    _activate(env, room, cid, actor)


def _sign_activate_run(env, room, cid, actor="user:bluegold"):
    _sign(env, room, cid, actor)
    _activate(env, room, cid, actor)
    _run(env, room, cid, actor)


def _claim_all(env, room):
    for role in ALL_ROLES:
        env.claim(f"user:{role}", room)


def _find_contract(items, title_part: str):
    matches = [item for item in items if title_part in item.get("title", "")]
    assert len(matches) == 1, f"expected one contract containing {title_part!r}, got {[m['title'] for m in items]}"
    return matches[0]


def _contract(env, room, cid) -> dict:
    with env.use_room(room):
        record = get_contract_record(cid)
        assert record is not None, f"contract {cid} missing"
        return {
            "contract_id": cid,
            "title": record.title,
            "status": record.status,
            "rule_state": json.loads(record.rule_state_json or "{}"),
            "signed": list(record.signed_parties),
            "required": list(record.required_signers),
        }


def _right(env, room, at: str) -> dict:
    with env.use_room(room):
        view = rights_service.get_credential(SLOT_ID, viewer_id=ISSUER_ID, at=at)
        assert view is not None
        return view


def _right_events(env, room) -> list[dict]:
    with env.use_room(room):
        return list_right_events(SLOT_ID)


def _ledger(env, room) -> list[dict]:
    with env.use_room(room):
        rows = get_connection().execute(
            "SELECT account_id, asset_type, symbol, delta, event_id FROM ledger_entries ORDER BY rowid"
        ).fetchall()
        return [dict(row) for row in rows]


def _ledger_count(env, room) -> int:
    return len(_ledger(env, room))


def _event_count(env, room) -> int:
    with env.use_room(room):
        row = get_connection().execute("SELECT COUNT(*) AS c FROM events").fetchone()
        return int(row["c"])


def _cash_ledger_rows(env, room) -> list[tuple[str, float]]:
    return sorted(
        (row["account_id"], round(float(row["delta"]), 2))
        for row in _ledger(env, room)
        if row["asset_type"] == "CASH"
    )


def _cash_sum(env, room, account_id: str) -> float:
    with env.use_room(room):
        row = get_connection().execute(
            "SELECT COALESCE(SUM(delta), 0) AS total FROM ledger_entries "
            "WHERE account_id = ? AND asset_type = 'CASH'",
            (account_id,),
        ).fetchone()
        return float(row["total"])


def _inbox_text(env, actor: str, room) -> str:
    return "\n".join(str(item.get("text") or "") for item in env.inbox(actor, room))


def _public_text(env, room) -> str:
    return "\n".join(str(item.get("text") or "") for item in env.public_feed(room))


def _chronicle_text(env, room) -> str:
    return "\n".join(str(entry.get("text") or "") for entry in env.chronicle(room)["entries"])


def _assert_absent(haystack: str, needles, label: str) -> None:
    for needle in needles:
        assert needle not in haystack, f"{label} unexpectedly contains {needle!r}"


def _assert_balances(env, room, expected: dict, label: str = "") -> None:
    with env.use_room(room):
        for account_id, amount in expected.items():
            actual = _cash(account_id)
            assert actual == pytest.approx(amount, abs=0.005), (
                f"{label}: {account_id} cash {actual} != {amount}"
            )


# -- full-branch helpers ---------------------------------------------------


def _play_b1(env, room):
    env.set_time(D1)
    start_state = env.start(room, external_outcome="B", customer_offer=DEFAULT_CUSTOMER_OFFER)
    _claim_all(env, room)
    _sign_activate_run(env, room, start_state["contracts"]["info"])
    env.set_time(D2_12)
    resolved_state = env.resolve(room)
    env.set_time(D2_15)
    _sign_activate(env, room, resolved_state["contracts"]["repayment"])
    _sign_activate(env, room, resolved_state["contracts"]["closing"])
    _run(env, room, resolved_state["contracts"]["closing"])
    env.set_time(D3_12)
    final_state = env.next_day(room)
    return {"start": start_state, "resolved": resolved_state, "final": final_state}


def _play_b3(env, room):
    env.set_time(D1)
    start_state = env.start(room, external_outcome="B", customer_offer=credits(3.5))
    _claim_all(env, room)
    _sign_activate_run(env, room, start_state["contracts"]["info"])
    env.set_time(D2_12)
    resolved_state = env.resolve(room)
    env.set_time(D3_12)
    final_state = env.next_day(room)
    return {"start": start_state, "resolved": resolved_state, "final": final_state}


def _play_c(env, room):
    env.set_time(D1)
    start_state = env.start(room, external_outcome="C", customer_offer=DEFAULT_CUSTOMER_OFFER)
    _claim_all(env, room)
    _sign_activate_run(env, room, start_state["contracts"]["info"])
    env.set_time(D2_12)
    resolved_state = env.resolve(room)
    env.set_time(D3_12)
    final_state = env.next_day(room)
    return {"start": start_state, "resolved": resolved_state, "final": final_state}


def _b1_expected_final():
    return {
        "project:bluegold": credits(68),
        "project:bank": credits(21),
        "project:logistics": credits(2),
        "project:broker": credits(11),
        "external:seller": credits(80),
        "external:repayment": 0.0,
        "external:customer": credits(10),
        "external:old_project": 0.0,
        "external:carrier": 0.0,
    }


# ---------------------------------------------------------------------------
# 1. B1: fixed paper table, player-signed contracts, atomic cash+right
# ---------------------------------------------------------------------------


def test_b1_playthrough_matches_paper_table_and_settles_atomically(env):
    room = env.room
    env.set_time(D1)
    start_state = env.start(room)

    # Fixed seed, fixed currency precision, saved logical deadline.
    assert start_state["seed"] == SEED
    assert start_state["currency"] == CURRENCY
    assert start_state["currency"]["unit_credits"] == 10000.0
    assert start_state["currency"]["precision"] == 2
    assert start_state["times"]["external_at"] == D2_12
    assert start_state["times"]["deadline"] == DEADLINE
    assert start_state["inputs"] == {
        "external_outcome": "B",
        "customer_offer": credits(1),
        "fee_payer": "BANK",
    }
    assert start_state["phase"] == "started"
    assert start_state["contracts"]["info"]

    # Real verifiable right issued to logistics with the deadline expiry.
    right = _right(env, room, D1)
    assert right["credential_id"] == SLOT_ID
    assert right["kind"] == "SHIPPING_SLOT"
    assert right["issuer_id"] == ISSUER_ID
    assert right["holder_id"] == SLOT_HOLDER
    assert right["subject_id"] == SLOT_SUBJECT
    assert right["status"] == "ACTIVE"
    assert right["version"] == 1
    assert right["valid"] is True
    assert right["expires_at"] == DEADLINE
    assert [e["event_type"] for e in _right_events(env, room)] == ["ISSUED"]

    _claim_all(env, room)

    # -- day-1 visibility: public tender vs four private briefs + warning --
    bg = _inbox_text(env, "user:bluegold", room)
    bank = _inbox_text(env, "user:bank", room)
    logistics = _inbox_text(env, "user:logistics", room)
    broker = _inbox_text(env, "user:broker", room)
    observer = _inbox_text(env, "user:observer", room)
    public_start = _public_text(env, room)

    assert TENDER_TEXT in public_start
    assert TENDER_TEXT in observer
    assert MARKERS["bluegold"] in bg and MARKERS["warning"] in bg
    assert MARKERS["bank"] in bank and "4 万" in bank and "旧项目" in bank
    assert MARKERS["logistics"] in logistics and "普通客户" in logistics
    assert MARKERS["broker"] in broker
    # Each role's unique marker never appears in another role's inbox or public.
    for marker in (MARKERS["bluegold"], MARKERS["warning"]):
        for other_name, other_text in (
            ("bank", bank),
            ("logistics", logistics),
            ("broker", broker),
            ("observer", observer),
            ("public", public_start),
        ):
            assert marker not in other_text, f"{marker} leaked into {other_name}"
    for marker in (MARKERS["bank"],):
        for other_name, other_text in (
            ("bluegold", bg),
            ("logistics", logistics),
            ("broker", broker),
            ("observer", observer),
            ("public", public_start),
        ):
            assert marker not in other_text, f"{marker} leaked into {other_name}"
    for marker in (MARKERS["logistics"],):
        for other_name, other_text in (
            ("bluegold", bg),
            ("bank", bank),
            ("broker", broker),
            ("observer", observer),
            ("public", public_start),
        ):
            assert marker not in other_text, f"{marker} leaked into {other_name}"
    for marker in (MARKERS["broker"],):
        for other_name, other_text in (
            ("bluegold", bg),
            ("bank", bank),
            ("logistics", logistics),
            ("observer", observer),
            ("public", public_start),
        ):
            assert marker not in other_text, f"{marker} leaked into {other_name}"
    # Private facts never reach the public flow or an unaffected observer.
    for secret in ("4 万", "四万", "普通客户", "旧项目", "密记"):
        assert secret not in public_start, secret
        assert secret not in observer, secret
    assert "4 万" not in bg and "四万" not in bg
    assert "4 万" not in logistics and "普通客户" in logistics
    assert "4 万" not in broker and "普通客户" not in broker

    # -- authz on admin and private inboxes ---------------------------------
    assert env.client.get(
        "/news/inbox/user:bank", headers=env.player_headers("user:bluegold", room)
    ).status_code == 403
    assert env.client.get(
        "/admin/bluegold/state", headers=env.player_headers("user:bluegold", room)
    ).status_code == 403
    assert env.client.post(
        "/admin/bluegold/start", headers={"X-Room-Id": room}, json={}
    ).status_code == 403
    assert env.client.post(
        "/admin/bluegold/start",
        headers={**env.player_headers("user:bluegold", room), "X-Admin-Token": "wrong"},
        json={},
    ).status_code == 403

    # -- the broker-created info contract is pre-signed by NPCs only -------
    contracts = env.player_contracts("user:bluegold", room)
    info = _find_contract(contracts, "预警情报")
    assert info["status"] == "DRAFT"
    assert set(info["signatures"]) == {"user:broker", "user:bank"}
    assert "user:bluegold" not in info["signatures"]

    # Player signs / activates / triggers with their own session (HTTP).
    _sign_activate_run(env, room, info["contract_id"])
    info_rec = _contract(env, room, info["contract_id"])
    assert info_rec["status"] == "SETTLED"
    assert info_rec["rule_state"]["r_info_fee"]["runs"] == 1
    _assert_balances(
        env,
        room,
        {"project:bank": credits(21), "project:broker": credits(11)},
        "after info fee",
    )

    # -- day-2 12:00: external fact + deterministic NPC decisions -----------
    env.set_time(D2_12)
    resolved = env.resolve(room)
    assert resolved["phase"] == "resolved"
    assert resolved["external"]["backup_slot"] == "AVAILABLE"
    assert resolved["external"]["customer_offer"] == credits(1)

    start_log = resolved["decisions"]["start"]["logistics"]
    resolve_log = resolved["decisions"]["resolve"]["logistics"]
    start_bank = resolved["decisions"]["start"]["bank"]
    resolve_bank = resolved["decisions"]["resolve"]["bank"]
    assert start_log["decision"] == "ACCEPT_IF_OFFER_STANDS"
    assert resolve_log["decision"] == "ACCEPT_TRANSFER"
    assert resolve_log["visible_evidence"]["ordinary_customer_offer"] == credits(1)
    assert start_bank["decision"] == "INDICATIVE_LEND_IF_CAPACITY_VERIFIED"
    assert resolve_bank["decision"] == "ACCEPT_LEND_AND_BEAR_FEES"
    assert resolve_bank["visible_evidence"]["capacity_verified"] is True
    assert resolve_bank["visible_evidence"]["own_old_project_loss_if_project_fails"] == OLD_PROJECT_LOSS
    assert resolve_bank["visible_evidence"]["logistics_decision"]["decision"] == "ACCEPT_TRANSFER"
    # Bank's evidence never contains logistics' private fallback offer.
    bank_evidence = json.dumps(resolve_bank["visible_evidence"], ensure_ascii=False)
    _assert_absent(
        bank_evidence,
        ("ordinary_customer_offer", "customer_offer", "35000", "3.5"),
        "bank decision evidence",
    )

    contracts = env.player_contracts("user:bluegold", room)
    repayment = _find_contract(contracts, "次日偿还")
    closing = _find_contract(contracts, "一揽子交割")
    assert repayment["status"] == "DRAFT"
    assert set(repayment["signatures"]) == {"user:bank"}
    assert closing["status"] == "DRAFT"
    assert set(closing["signatures"]) == {"user:logistics", "user:bank", "external:seller"}
    assert "user:bluegold" not in closing["signatures"]
    assert "user:bluegold" not in repayment["signatures"]

    # Right has not moved before the atomic closing.
    right = _right(env, room, D2_12)
    assert right["holder_id"] == SLOT_HOLDER and right["version"] == 1 and right["status"] == "ACTIVE"

    # Day-2 receipts: private to the right roles; public notice has only public facts.
    bg2 = _inbox_text(env, "user:bluegold", room)
    bank2 = _inbox_text(env, "user:bank", room)
    logistics2 = _inbox_text(env, "user:logistics", room)
    assert "第七航次原定时段已撤销。备用时段仍登记在轨道物流名下，尚未锁定。" in bg2
    assert "普通客户当前报价：1 万信用点" in logistics2
    assert "原船期凭证已失效。尚未收到替代运力证明。" in bank2
    assert MARKERS["offer"] in bg2
    public_resolved = _public_text(env, room)
    assert PUBLIC_NOTICE_B in public_resolved
    for secret in (
        "普通客户",
        "原船期凭证已失效",
        "备用时段仍登记",
        "密记",
        MARKERS["offer"],
    ):
        assert secret not in public_resolved, secret

    # -- day-2 15:00: player signs + activates + triggers the closing ------
    env.set_time(D2_15)
    _sign_activate(env, room, repayment["contract_id"])
    assert _contract(env, room, repayment["contract_id"])["status"] == "ACTIVE"

    _sign_activate(env, room, closing["contract_id"])
    closing_rec = _contract(env, room, closing["contract_id"])
    assert closing_rec["status"] == "ACTIVE"
    assert set(closing_rec["signed"]) == {
        "user:logistics",
        "user:bluegold",
        "user:bank",
        "external:seller",
    }

    # Player triggers the contract that carries cash + the RIGHT atomically.
    _run(env, room, closing["contract_id"])
    closing_rec = _contract(env, room, closing["contract_id"])
    assert closing_rec["status"] == "SETTLED"
    assert closing_rec["rule_state"]["r_close"]["runs"] == 1

    _assert_balances(
        env,
        room,
        {
            "project:bluegold": 0.0,
            "project:bank": credits(1),
            "project:logistics": credits(2),
            "project:broker": credits(11),
            "external:seller": credits(80),
            "external:repayment": credits(88),
        },
        "after closing",
    )
    # Paper table: project sum is 14 万 after closing; 80 万 left to the seller.
    with env.use_room(room):
        project_sum = sum(_cash(a) for a in PROJECT_INITIAL)
        assert project_sum == pytest.approx(credits(14))
    assert sum(float(r["delta"]) for r in _ledger(env, room) if r["asset_type"] == "CASH") == pytest.approx(0.0)

    # Atomic cash + RIGHT: both legs landed, right is version 2 in bluegold's project.
    right = _right(env, room, D2_15)
    assert right["holder_id"] == PROJECT_ACCOUNTS["bluegold"]
    assert right["version"] == 2
    assert right["status"] == "ACTIVE"
    assert right["valid"] is True
    events = _right_events(env, room)
    assert [e["event_type"] for e in events] == ["ISSUED", "TRANSFERRED"]
    assert events[-1]["from_holder"] == SLOT_HOLDER
    assert events[-1]["to_holder"] == PROJECT_ACCOUNTS["bluegold"]
    assert events[-1]["version"] == 2

    assert _cash_ledger_rows(env, room) == sorted(
        [
            ("project:bank", -10000.0),
            ("project:broker", 10000.0),
            ("project:bank", -180000.0),
            ("external:seller", 180000.0),
            ("project:bank", -20000.0),
            ("project:logistics", 20000.0),
            ("project:bluegold", -620000.0),
            ("external:seller", 620000.0),
        ]
    )
    right_rows = [(r["account_id"], r["delta"]) for r in _ledger(env, room) if r["asset_type"] == "RIGHT"]
    assert sorted(right_rows) == sorted([("project:logistics", -1.0), ("project:bluegold", 1.0)])
    assert all(r["symbol"] == SLOT_ID for r in _ledger(env, room) if r["asset_type"] == "RIGHT")

    # Retrying a settled contract is a zero-increment no-op.
    with env.use_room(room):
        before_bal = {a: _cash(a) for a in SCENARIO_ACCOUNTS}
    before_ledger = _ledger_count(env, room)
    before_events = _event_count(env, room)
    _run(env, room, closing["contract_id"])
    with env.use_room(room):
        assert {a: _cash(a) for a in SCENARIO_ACCOUNTS} == before_bal
    assert _ledger_count(env, room) == before_ledger
    assert _event_count(env, room) == before_events
    assert _contract(env, room, closing["contract_id"])["rule_state"]["r_close"]["runs"] == 1
    assert _right(env, room, D2_15)["version"] == 2

    # Personal account vs project account: project account is empty, but the
    # player identity still has personal funds and full signing capability.
    with env.use_room(room):
        assert _cash("project:bluegold") == 0.0
        assert _cash("user:bluegold") == pytest.approx(PERSONAL_INITIAL)
        assert get_snapshot("user:bluegold").status == "ACTIVE"
        assert_player_can_act("user:bluegold")
        assert _cash("user:bank") == pytest.approx(PERSONAL_INITIAL)
        assert _cash("user:logistics") == pytest.approx(PERSONAL_INITIAL)
        assert _cash("user:broker") == pytest.approx(PERSONAL_INITIAL)

    # -- next day: external inflow, repayment, world history ---------------
    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["phase"] == "finalized"
    assert final["outcome"]["project_succeeded"] is True
    assert final["outcome"]["seller_paid"] == credits(80)
    assert final["outcome"]["next_day_inflow"] == NEXT_DAY_INFLOW
    assert final["outcome"]["loan_repaid"] == LOAN_REPAYMENT
    assert _contract(env, room, repayment["contract_id"])["status"] == "SETTLED"
    assert _contract(env, room, repayment["contract_id"])["rule_state"]["r_repay"]["runs"] == 1
    assert _contract(env, room, final["contracts"]["next_day_inflow"])["status"] == "SETTLED"
    assert _contract(env, room, closing["contract_id"])["status"] == "SETTLED"

    _assert_balances(env, room, _b1_expected_final(), "B1 final")
    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(68),
            "project:bank": credits(21),
            "project:logistics": credits(2),
            "project:broker": credits(11),
            "external:seller": credits(80),
        },
        "B1 final (visible table)",
    )
    # Paper increments: +6, -1, +2, +1 万.
    with env.use_room(room):
        assert _cash("project:bluegold") - PROJECT_INITIAL["project:bluegold"] == pytest.approx(credits(6))
        assert _cash("project:bank") - PROJECT_INITIAL["project:bank"] == pytest.approx(-credits(1))
        assert _cash("project:logistics") - PROJECT_INITIAL["project:logistics"] == pytest.approx(credits(2))
        assert _cash("project:broker") - PROJECT_INITIAL["project:broker"] == pytest.approx(credits(1))
        project_sum = sum(_cash(a) for a in PROJECT_INITIAL)
        assert project_sum == pytest.approx(credits(102))

    # Every cash movement is backed by a ledger row; the world is conserved.
    for account_id in (*SCENARIO_ACCOUNTS, *PERSONAL_ACCOUNTS):
        with env.use_room(room):
            expected_delta = _cash(account_id) - final["initial_balances"][account_id]
        assert _cash_sum(env, room, account_id) == pytest.approx(expected_delta), account_id
    with env.use_room(room):
        total = sum(_cash(a) for a in (*SCENARIO_ACCOUNTS, *PERSONAL_ACCOUNTS))
    assert total == pytest.approx(credits(196))  # 192 万 project/external + 4 万 personal
    assert [e["event_type"] for e in _right_events(env, room)] == ["ISSUED", "TRANSFERRED"]


# ---------------------------------------------------------------------------
# 2. B1: public/private boundaries, personal histories and restart
# ---------------------------------------------------------------------------


def test_b1_public_private_boundaries_personal_history_and_restart(env):
    room = env.room
    result = _play_b1(env, room)
    final = result["final"]
    info_id = final["contracts"]["info"]
    closing_id = final["contracts"]["closing"]

    public_text = _public_text(env, room)
    feed = env.public_feed(room)
    assert feed[0]["text"] == PUBLIC_RESULT_SUCCESS  # closing fact time is the latest public fact
    assert PUBLIC_NOTICE_B in public_text and TENDER_TEXT in public_text
    chronicle = env.chronicle(room)
    entries = chronicle["entries"]
    assert [entry["kind"] for entry in entries] == [
        "tender",
        "external_notice",
        "closing",
        "next_day",
    ]
    assert entries[2]["at"] == D2_15  # closing fact time, not the next-day write time
    assert entries[3]["at"] == D3_12
    assert entries[2]["text"] == PUBLIC_RESULT_SUCCESS
    # Public history never leaks private numbers, private sources or input knobs.
    public_blob = public_text + "\n" + _chronicle_text(env, room) + "\n" + json.dumps(chronicle)
    _assert_absent(
        public_blob,
        (
            "4 万",
            "四万",
            "旧项目",
            "普通客户",
            "3.5",
            "35000",
            "密记",
            "私人复盘",
            "customer_offer",
            "external_outcome",
            *MARKERS.values(),
        ),
        "public history",
    )

    bg = _inbox_text(env, "user:bluegold", room)
    bank = _inbox_text(env, "user:bank", room)
    logistics = _inbox_text(env, "user:logistics", room)
    broker = _inbox_text(env, "user:broker", room)
    observer = _inbox_text(env, "user:observer", room)

    # Personal reviews landed only in the owning inbox.
    assert "【蓝金私人复盘】" in bg and "最终 68 万" in bg
    assert "【公民银行私人复盘】" in bank and "4 万损失" in bank
    assert "【轨道物流私人复盘】" in logistics and "最终 2 万" in logistics
    assert "【独立经纪人私人复盘】" in broker and "情报费 1 万" in broker
    assert "私人复盘" not in observer and "私人复盘" not in public_text

    # Bluegold never learns the bank's 4 万, logistics' fallback or other sources.
    _assert_absent(
        bg,
        ("4 万", "四万", "普通客户", "3.5", "35000", MARKERS["bank"], MARKERS["logistics"], MARKERS["broker"]),
        "bluegold inbox",
    )
    assert MARKERS["bluegold"] in bg and MARKERS["warning"] in bg and MARKERS["offer"] in bg
    # Bank knows its own loss; it must not learn the ordinary-customer fallback.
    _assert_absent(
        bank,
        ("普通客户", "3.5", "35000", MARKERS["bluegold"], MARKERS["logistics"], MARKERS["broker"]),
        "bank inbox",
    )
    assert "4 万" in bank and "旧项目" in bank
    # Logistics knows its fallback, not the bank's private loss or broker source.
    _assert_absent(
        logistics,
        ("4 万", "四万", "旧项目", MARKERS["bank"], MARKERS["bluegold"], MARKERS["broker"]),
        "logistics inbox",
    )
    assert "普通客户" in logistics and "1 万" in logistics
    # Broker only knows the bank's exposure qualitatively, never the amount.
    _assert_absent(
        broker,
        ("4 万", "四万", "普通客户", "3.5", "35000", MARKERS["bank"], MARKERS["bluegold"], MARKERS["logistics"]),
        "broker inbox",
    )
    assert "旧项目" in broker and "不知道精确金额" in broker
    # Observer only sees broadcast material.
    _assert_absent(
        observer,
        ("密记", "私人复盘", "4 万", "旧项目", "普通客户", "3.5", "35000", *MARKERS.values()),
        "observer inbox",
    )
    assert TENDER_TEXT in observer and PUBLIC_RESULT_SUCCESS in observer

    # Two different personal histories: they explain what each side knew/signed.
    history = final["personal_history"]
    assert "old_project_loss_if_project_fails=4万" in json.dumps(history["bank"]["knows"], ensure_ascii=False)
    assert "old_project_loss" not in json.dumps(history["bluegold"]["knows"], ensure_ascii=False)
    assert {entry["contract"] for entry in history["bluegold"]["signed"]} == {"info", "repayment", "closing"}
    assert {entry["contract"] for entry in history["bank"]["signed"]} == {"info", "repayment", "closing"}
    assert {entry["contract"] for entry in history["logistics"]["signed"]} == {"closing"}
    assert {entry["contract"] for entry in history["broker"]["signed"]} == {"info"}
    assert history["bluegold"]["review_text"] != history["bank"]["review_text"] != history["logistics"]["review_text"]
    assert history["bluegold"]["outcome"]["final_project_cash"] == pytest.approx(credits(68))
    assert history["bank"]["outcome"]["final_project_cash"] == pytest.approx(credits(21))
    assert history["logistics"]["outcome"]["final_project_cash"] == pytest.approx(credits(2))
    assert history["broker"]["outcome"]["final_project_cash"] == pytest.approx(credits(11))

    # next_day is idempotent: repeated call adds no cash, no news and no ledger.
    with env.use_room(room):
        balances_before = {a: _cash(a) for a in SCENARIO_ACCOUNTS}
    ledger_before = _ledger_count(env, room)
    events_before = _event_count(env, room)
    feed_before = [item["text"] for item in env.public_feed(room)]
    review_before = len(env.inbox("user:bluegold", room))
    again = env.next_day(room)
    assert again["phase"] == "finalized"
    with env.use_room(room):
        assert {a: _cash(a) for a in SCENARIO_ACCOUNTS} == balances_before
    assert _ledger_count(env, room) == ledger_before
    assert _event_count(env, room) == events_before
    assert [item["text"] for item in env.public_feed(room)] == feed_before
    assert len(env.inbox("user:bluegold", room)) == review_before

    # Private contract reads remain restricted to parties.
    assert env.client.get(
        f"/contracts/{closing_id}", headers=env.player_headers("user:observer", room)
    ).status_code == 403
    assert env.client.get(
        f"/contracts/{info_id}", headers=env.player_headers("user:bluegold", room)
    ).status_code == 200

    # Process/connection restart: state, history and balances are read from SQLite.
    env.rebuild_client()
    restored = env.state(room)
    assert restored["phase"] == "finalized"
    assert restored["outcome"]["project_succeeded"] is True
    assert restored["outcome"]["loan_repaid"] == LOAN_REPAYMENT
    assert restored["personal_history"]["bluegold"]["review_text"] == history["bluegold"]["review_text"]
    assert restored["personal_history"]["bank"]["review_text"] == history["bank"]["review_text"]
    assert env.chronicle(room)["entries"] == entries
    _assert_balances(env, room, _b1_expected_final(), "after restart")
    # Admin-only state remains protected after restart.
    assert env.client.get("/admin/bluegold/state", headers={"X-Room-Id": room}).status_code == 403
    assert env.admin_get("/admin/bluegold/state", room).status_code == 200


# ---------------------------------------------------------------------------
# 3. B3: logistics refuses (visible customer offer change); no debt for bluegold
# ---------------------------------------------------------------------------


def test_b3_refuses_slot_and_loan_without_debt(env):
    room = env.room
    result = _play_b3(env, room)
    start, resolved, final = result["start"], result["resolved"], result["final"]

    assert start["inputs"]["external_outcome"] == "B"
    assert start["inputs"]["customer_offer"] == credits(3.5)

    log_start = resolved["decisions"]["start"]["logistics"]
    log_res = resolved["decisions"]["resolve"]["logistics"]
    bank_start = resolved["decisions"]["start"]["bank"]
    bank_res = resolved["decisions"]["resolve"]["bank"]
    # Same day-1 starting point as B1: logistics would accept at a 1 万 fallback.
    assert log_start["decision"] == "ACCEPT_IF_OFFER_STANDS"
    assert log_start["visible_evidence"]["ordinary_customer_offer"] == credits(1)
    # Day-2 visible evidence changed: fallback is now 3.5 万 > 2 万.
    assert log_res["decision"] == "REFUSE_AND_SELL_EXTERNAL"
    assert log_res["visible_evidence"]["ordinary_customer_offer"] == credits(3.5)
    assert "3.5 万" in log_res["rationale"]
    assert bank_start["decision"] == "INDICATIVE_LEND_IF_CAPACITY_VERIFIED"
    assert bank_res["decision"] == "REFUSE_LOAN"
    assert bank_res["visible_evidence"]["capacity_verified"] is False
    # Bank still does not see logistics' private fallback offer.
    bank_evidence = json.dumps(bank_res["visible_evidence"], ensure_ascii=False)
    _assert_absent(bank_evidence, ("ordinary_customer_offer", "customer_offer", "35000", "3.5"), "bank evidence")

    # No loan or closing contract was created for bluegold; only the info
    # contract plus the external ordinary-customer sale.
    assert "closing" not in final["contracts"]
    assert "repayment" not in final["contracts"]
    assert "ordinary_sale" in final["contracts"]
    sale = _contract(env, room, final["contracts"]["ordinary_sale"])
    assert sale["status"] == "SETTLED"
    assert sale["rule_state"]["r_ordinary_sale"]["runs"] == 1

    # Right went to the ordinary customer, never to bluegold.
    right = _right(env, room, D2_12)
    assert right["holder_id"] == "external:customer"
    assert right["version"] == 2
    assert right["status"] == "ACTIVE"
    events = _right_events(env, room)
    assert [e["event_type"] for e in events] == ["ISSUED", "TRANSFERRED"]
    assert events[-1]["to_holder"] == "external:customer"

    assert final["phase"] == "finalized"
    assert final["outcome"]["project_succeeded"] is False
    assert final["outcome"]["old_project_loss_paid"] is True
    assert final["outcome"]["seller_paid"] == 0.0

    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(62),
            "project:bank": credits(17),
            "project:logistics": credits(3.5),
            "project:broker": credits(11),
            "external:seller": 0.0,
            "external:repayment": credits(88),
            "external:customer": credits(6.5),
            "external:old_project": credits(4),
        },
        "B3 final",
    )
    # Information trade 1 万 stands; no loan / shipping fee / seller payment.
    assert _cash_ledger_rows(env, room) == sorted(
        [
            ("project:bank", -10000.0),
            ("project:broker", 10000.0),
            ("external:customer", -35000.0),
            ("project:logistics", 35000.0),
            ("project:bank", -40000.0),
            ("external:old_project", 40000.0),
        ]
    )
    # The bank's 4 万 loss is external and is not bluegold's debt.
    bank_out = [row for row in _ledger(env, room) if row["account_id"] == "external:old_project"]
    assert len(bank_out) == 1 and bank_out[0]["delta"] == pytest.approx(OLD_PROJECT_LOSS)
    for row in _ledger(env, room):
        if row["asset_type"] == "CASH" and row["account_id"] in {"project:bluegold", "external:seller"}:
            assert row["delta"] == 0

    # Personal history: bank refused, logistics refused and sold externally,
    # bluegold never signed a debt instrument.
    history = final["personal_history"]
    assert {entry["contract"] for entry in history["bluegold"]["signed"]} == {"info"}
    assert history["bank"]["refused"] and "拒绝放款" in history["bank"]["refused"][0]
    assert "closing" not in {entry["contract"] for entry in history["bank"]["signed"]}
    assert "closing" not in {entry["contract"] for entry in history["bluegold"]["signed"]}
    assert "ordinary_sale" in {entry["contract"] for entry in history["logistics"]["signed"]}
    assert "拒绝" in history["logistics"]["refused"][0]

    # Visibility: customer offer stays private to logistics; 4 万 stays with bank.
    public_blob = _public_text(env, room) + "\n" + _chronicle_text(env, room)
    _assert_absent(
        public_blob,
        ("4 万", "四万", "旧项目", "普通客户", "3.5", "35000", "密记", "私人复盘", *MARKERS.values()),
        "B3 public history",
    )
    assert PUBLIC_RESULT_FAILURE_B in public_blob
    bg = _inbox_text(env, "user:bluegold", room)
    bank = _inbox_text(env, "user:bank", room)
    logistics = _inbox_text(env, "user:logistics", room)
    broker = _inbox_text(env, "user:broker", room)
    observer = _inbox_text(env, "user:observer", room)
    _assert_absent(
        bg,
        ("4 万", "四万", "普通客户", "3.5", "35000", MARKERS["bank"], MARKERS["logistics"], MARKERS["broker"]),
        "B3 bluegold inbox",
    )
    _assert_absent(
        bank,
        ("普通客户", "3.5", "35000", MARKERS["bluegold"], MARKERS["logistics"], MARKERS["broker"]),
        "B3 bank inbox",
    )
    assert "4 万" in bank
    assert "3.5 万" in logistics and "普通客户" in logistics
    _assert_absent(
        logistics,
        ("4 万", "四万", "旧项目", MARKERS["bank"], MARKERS["bluegold"], MARKERS["broker"]),
        "B3 logistics inbox",
    )
    _assert_absent(
        broker,
        ("4 万", "四万", "普通客户", "3.5", "35000", MARKERS["bank"], MARKERS["bluegold"], MARKERS["logistics"]),
        "B3 broker inbox",
    )
    _assert_absent(observer, ("密记", "私人复盘", "4 万", "旧项目", "普通客户", "3.5", *MARKERS.values()), "B3 observer inbox")
    assert PUBLIC_RESULT_FAILURE_B in observer


# ---------------------------------------------------------------------------
# 4. C: both slots withdrawn; completed info trade stands, no fictitious deal
# ---------------------------------------------------------------------------


def test_c_both_slots_cancelled_keeps_info_trade_without_fictitious_closing(env):
    room = env.room
    result = _play_c(env, room)
    resolved, final = result["resolved"], result["final"]

    assert resolved["external"]["outcome"] == "C"
    assert resolved["external"]["backup_slot"] == "CANCELLED"
    assert resolved["decisions"]["resolve"]["logistics"]["decision"] == "REFUSE_NO_AVAILABLE_SLOT"
    assert resolved["decisions"]["resolve"]["bank"]["decision"] == "REFUSE_LOAN"
    assert "closing" not in final["contracts"]
    assert "repayment" not in final["contracts"]
    assert "ordinary_sale" not in final["contracts"]

    # Right is cancelled, not silently transferred.
    right = _right(env, room, D2_12)
    assert right["holder_id"] == SLOT_HOLDER
    assert right["status"] == "CANCELLED"
    assert right["version"] == 2
    assert right["valid"] is False
    events = _right_events(env, room)
    assert [e["event_type"] for e in events] == ["ISSUED", "CANCELLED"]
    assert events[-1]["actor_id"] == ISSUER_ID

    # The independent info trade was already completed and is kept.
    info = _contract(env, room, final["contracts"]["info"])
    assert info["status"] == "SETTLED"
    assert info["rule_state"]["r_info_fee"]["runs"] == 1

    assert final["outcome"]["project_succeeded"] is False
    assert final["outcome"]["seller_paid"] == 0.0
    assert final["outcome"]["old_project_loss_paid"] is True
    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(62),
            "project:bank": credits(17),
            "project:logistics": 0.0,
            "project:broker": credits(11),
            "external:seller": 0.0,
            "external:repayment": credits(88),
            "external:customer": credits(10),
            "external:old_project": credits(4),
        },
        "C final",
    )
    # Only the completed info fee and the external old-business loss moved;
    # no conditional shipping fee, loan or seller payment was charged.
    assert _cash_ledger_rows(env, room) == sorted(
        [
            ("project:bank", -10000.0),
            ("project:broker", 10000.0),
            ("project:bank", -40000.0),
            ("external:old_project", 40000.0),
        ]
    )
    assert "project:logistics" not in {r["account_id"] for r in _ledger(env, room) if r["asset_type"] == "CASH"}

    history = final["personal_history"]
    assert history["broker"]["outcome"]["info_fee_paid"] is True
    assert history["bluegold"]["signed"] and {e["contract"] for e in history["bluegold"]["signed"]} == {"info"}
    assert "closing" not in {entry["contract"] for entry in history["bluegold"]["contracts"]}
    assert "拒绝" in history["bank"]["refused"][0] and "拒绝" in history["logistics"]["refused"][0]

    public_blob = _public_text(env, room) + "\n" + _chronicle_text(env, room)
    assert PUBLIC_NOTICE_C in public_blob and PUBLIC_RESULT_FAILURE_C in public_blob
    _assert_absent(
        public_blob,
        ("4 万", "四万", "旧项目", "普通客户", "3.5", "35000", "密记", "私人复盘", *MARKERS.values()),
        "C public history",
    )
    bg = _inbox_text(env, "user:bluegold", room)
    bank = _inbox_text(env, "user:bank", room)
    logistics = _inbox_text(env, "user:logistics", room)
    broker = _inbox_text(env, "user:broker", room)
    observer = _inbox_text(env, "user:observer", room)
    _assert_absent(
        bg,
        ("4 万", "四万", "普通客户", "3.5", "35000", MARKERS["bank"], MARKERS["logistics"], MARKERS["broker"]),
        "C bluegold inbox",
    )
    _assert_absent(
        bank,
        ("普通客户", "3.5", "35000", MARKERS["bluegold"], MARKERS["logistics"], MARKERS["broker"]),
        "C bank inbox",
    )
    assert "4 万" in bank and "两个时段均停用" in bank
    _assert_absent(
        logistics,
        ("4 万", "四万", "旧项目", MARKERS["bank"], MARKERS["bluegold"], MARKERS["broker"]),
        "C logistics inbox",
    )
    assert "两个时段均停用" in logistics
    _assert_absent(
        broker,
        ("4 万", "四万", "普通客户", "3.5", "35000", MARKERS["bank"], MARKERS["bluegold"], MARKERS["logistics"]),
        "C broker inbox",
    )
    _assert_absent(observer, ("密记", "私人复盘", "4 万", "旧项目", "普通客户", "3.5", *MARKERS.values()), "C observer inbox")
    assert PUBLIC_RESULT_FAILURE_C in observer


# ---------------------------------------------------------------------------
# 5. one-input replay: B1 -> B3 changes only the visible day-2 customer offer
# ---------------------------------------------------------------------------


def test_single_input_change_b1_to_b3_changes_logistics_and_bank_decisions(env):
    room_b1 = env.room
    room_b3 = env.new_room()
    b1 = _play_b1(env, room_b1)
    b3 = _play_b3(env, room_b3)

    # Same initial world and same day-1 decisions; only the visible day-2
    # customer offer input differs between the two runs.
    s1, s3 = b1["start"], b3["start"]
    assert s1["seed"] == s3["seed"] == SEED
    assert s1["inputs"]["external_outcome"] == s3["inputs"]["external_outcome"] == "B"
    assert s1["inputs"]["customer_offer"] == credits(1)
    assert s3["inputs"]["customer_offer"] == credits(3.5)
    assert {k: v for k, v in s1["inputs"].items() if k != "customer_offer"} == {
        k: v for k, v in s3["inputs"].items() if k != "customer_offer"
    }
    assert s1["initial_balances"] == s3["initial_balances"]
    assert s1["times"] == s3["times"]
    assert s1["right"]["expires_at"] == s3["right"]["expires_at"]
    for seat in ("broker", "logistics", "bank"):
        d1 = s1["decisions"]["start"][seat]
        d3 = s3["decisions"]["start"][seat]
        assert d1["decision"] == d3["decision"], seat
        assert d1["quote"] == d3["quote"], seat
    assert b1["resolved"]["decisions"]["resolve"]["logistics"]["decision"] == "ACCEPT_TRANSFER"
    assert b3["resolved"]["decisions"]["resolve"]["logistics"]["decision"] == "REFUSE_AND_SELL_EXTERNAL"
    assert b1["resolved"]["decisions"]["resolve"]["bank"]["decision"] == "ACCEPT_LEND_AND_BEAR_FEES"
    assert b3["resolved"]["decisions"]["resolve"]["bank"]["decision"] == "REFUSE_LOAN"

    # Two sensible, different outcomes after changing one input.
    _assert_balances(env, room_b1, _b1_expected_final(), "B1 replay")
    _assert_balances(
        env,
        room_b3,
        {
            "project:bluegold": credits(62),
            "project:bank": credits(17),
            "project:logistics": credits(3.5),
            "project:broker": credits(11),
            "external:seller": 0.0,
            "external:repayment": credits(88),
            "external:customer": credits(6.5),
            "external:old_project": credits(4),
        },
        "B3 replay",
    )
    # Bluegold comes out ahead in B1, but keeps its 62 万 in B3; logistics earns
    # more in B3; the bank loses 1 万 in B1 vs 5 万 when the project fails.
    with env.use_room(room_b1):
        b1_bg = _cash("project:bluegold")
        b1_log = _cash("project:logistics")
        b1_bank = _cash("project:bank")
    with env.use_room(room_b3):
        b3_bg = _cash("project:bluegold")
        b3_log = _cash("project:logistics")
        b3_bank = _cash("project:bank")
    assert b1_bg > b3_bg
    assert b3_log > b1_log
    assert b1_bank > b3_bank

    # The changed input is traceable in the right place and nowhere public.
    assert b3["resolved"]["decisions"]["resolve"]["logistics"]["visible_evidence"]["ordinary_customer_offer"] == credits(3.5)
    public_b3 = _public_text(env, room_b3) + "\n" + _chronicle_text(env, room_b3)
    _assert_absent(public_b3, ("3.5", "35000", "普通客户", "4 万", "旧项目"), "B3 public")
    assert "3.5 万" not in _inbox_text(env, "user:bluegold", room_b3)
    assert "3.5 万" not in _inbox_text(env, "user:bank", room_b3)
    assert "3.5 万" in _inbox_text(env, "user:logistics", room_b3)
    # B3 has no binding closing/repayment contract for bluegold.
    assert "closing" not in b3["final"]["contracts"] and "repayment" not in b3["final"]["contracts"]
    assert "closing" in b1["final"]["contracts"] and "repayment" in b1["final"]["contracts"]


# ---------------------------------------------------------------------------
# 6. same initial state + same inputs replay to the same business result
# ---------------------------------------------------------------------------


def _business_signature(env, room, result) -> dict:
    final = result["final"]
    with env.use_room(room):
        balances = {
            account_id: round(_cash(account_id), 2)
            for account_id in (*SCENARIO_ACCOUNTS, *PERSONAL_ACCOUNTS)
        }
    ledger = sorted(
        (row["account_id"], row["asset_type"], row["symbol"], round(float(row["delta"]), 2))
        for row in _ledger(env, room)
    )
    right_events = [
        (
            event["event_type"],
            int(event["version"]),
            event.get("from_holder"),
            event.get("to_holder"),
            event.get("holder_id"),
            event.get("occurred_at"),
        )
        for event in _right_events(env, room)
    ]
    contracts = {}
    for key, cid in final["contracts"].items():
        record = _contract(env, room, cid)
        contracts[key] = {
            "status": record["status"],
            "rule_state": record["rule_state"],
            "signed": sorted(record["signed"]),
        }
    feed = _normalize_ids([item["text"] for item in env.public_feed(room)])
    chronicle = _normalize_ids(
        [(entry["at"], entry["kind"], entry["text"]) for entry in env.chronicle(room)["entries"]]
    )
    inboxes = {
        role: sorted(_normalize_ids([item["text"] for item in env.inbox(f"user:{role}", room)]))
        for role in ALL_ROLES
    }
    decisions = _normalize_ids(
        {
            stage: {
                seat: {
                    "decision": decision.get("decision"),
                    "quote": decision.get("quote"),
                    "visible_evidence": decision.get("visible_evidence"),
                }
                for seat, decision in seats.items()
            }
            for stage, seats in final["decisions"].items()
        }
    )
    history = _normalize_ids(
        {
            role: {
                "knows": value.get("knows"),
                "signed": value.get("signed"),
                "refused": value.get("refused"),
                "outcome": value.get("outcome"),
                "review": value.get("review_text"),
            }
            for role, value in final["personal_history"].items()
        }
    )
    return {
        "initial": final["initial_balances"],
        "balances": balances,
        "ledger": ledger,
        "right": right_events,
        "contracts": contracts,
        "feed": feed,
        "chronicle": chronicle,
        "inboxes": inboxes,
        "decisions": decisions,
        "history": history,
    }


def test_same_initial_state_same_inputs_replay_is_consistent(env):
    room_a = env.room
    room_b = env.new_room()
    # Reset the shared test clock so room B starts from the same initial time.
    run_a = _play_b1(env, room_a)
    run_b = _play_b1(env, room_b)

    sig_a = _business_signature(env, room_a, run_a)
    sig_b = _business_signature(env, room_b, run_b)
    assert sig_a == sig_b

    # Both runs hit the paper table exactly, not merely each other.
    assert sig_a["balances"]["project:bluegold"] == credits(68)
    assert sig_a["balances"]["project:bank"] == credits(21)
    assert sig_a["balances"]["project:logistics"] == credits(2)
    assert sig_a["balances"]["project:broker"] == credits(11)
    assert [event[0] for event in sig_a["right"]] == ["ISSUED", "TRANSFERRED"]
    assert sig_a["chronicle"] == sig_b["chronicle"]
    assert sig_a["inboxes"] == sig_b["inboxes"]


# ---------------------------------------------------------------------------
# 7. deadline expiry: closing defaults atomically, no half payment
# ---------------------------------------------------------------------------


def test_right_expiry_at_deadline_defaults_closing_atomically(env):
    room = env.room
    env.set_time(D1)
    start_state = env.start(room)
    _claim_all(env, room)
    _sign_activate_run(env, room, start_state["contracts"]["info"])
    env.set_time(D2_12)
    resolved = env.resolve(room)
    closing_id = resolved["contracts"]["closing"]
    repayment_id = resolved["contracts"]["repayment"]
    env.set_time(D2_15)
    _sign_activate(env, room, repayment_id)
    _sign_activate(env, room, closing_id)
    assert _contract(env, room, closing_id)["status"] == "ACTIVE"

    # Trigger at the exact deadline: the right has expired, so the mixed
    # cash+right rule defaults atomically.
    env.set_time(DEADLINE)
    _run(env, room, closing_id)
    closing = _contract(env, room, closing_id)
    assert closing["status"] == "DEFAULTED"
    assert closing["rule_state"]["r_close"]["runs"] == 1
    assert "r_seller" not in closing["rule_state"]

    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(62),
            "project:bank": credits(21),
            "project:logistics": 0.0,
            "project:broker": credits(11),
            "external:seller": 0.0,
        },
        "after expiry default",
    )
    right = _right(env, room, DEADLINE)
    assert right["status"] == "EXPIRED"
    assert right["holder_id"] == SLOT_HOLDER
    assert right["version"] == 2
    assert right["valid"] is False
    events = _right_events(env, room)
    assert [e["event_type"] for e in events] == ["ISSUED", "EXPIRED"]
    # No loan, shipping fee or seller payment moved; only the info fee did.
    assert _cash_ledger_rows(env, room) == sorted(
        [("project:bank", -10000.0), ("project:broker", 10000.0)]
    )

    # A retry against the defaulted contract is rejected and changes nothing.
    with env.use_room(room):
        before = {a: _cash(a) for a in SCENARIO_ACCOUNTS}
    ledger_before = _ledger_count(env, room)
    resp = _post(env, room, f"/contracts/{closing_id}/run_rules", "user:bluegold", {"actor_id": "user:bluegold"})
    assert resp.status_code == 400
    assert "defaulted" in resp.json()["detail"]
    with env.use_room(room):
        assert {a: _cash(a) for a in SCENARIO_ACCOUNTS} == before
    assert _ledger_count(env, room) == ledger_before
    assert _contract(env, room, closing_id)["status"] == "DEFAULTED"

    # Next day: project failed; old-business loss is external; the active
    # repayment obligation is terminated and never charged.
    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["outcome"]["project_succeeded"] is False
    assert final["outcome"]["old_project_loss_paid"] is True
    assert _contract(env, room, closing_id)["status"] == "DEFAULTED"
    assert _contract(env, room, repayment_id)["status"] == "TERMINATED"
    assert repayment_id in final["outcome"]["terminated_contracts"]
    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(62),
            "project:bank": credits(17),
            "project:logistics": 0.0,
            "project:broker": credits(11),
            "external:seller": 0.0,
            "external:old_project": credits(4),
            "external:repayment": credits(88),
        },
        "expiry final",
    )
    assert _cash_ledger_rows(env, room) == sorted(
        [
            ("project:bank", -10000.0),
            ("project:broker", 10000.0),
            ("project:bank", -40000.0),
            ("external:old_project", 40000.0),
        ]
    )
    public_blob = _public_text(env, room) + "\n" + _chronicle_text(env, room)
    assert PUBLIC_RESULT_FAILURE_B in public_blob
    _assert_absent(public_blob, ("4 万", "旧项目", "普通客户", "3.5", *MARKERS.values()), "expiry public")


# ---------------------------------------------------------------------------
# 8. insufficient bank funds: closing defaults atomically, no half payment
# ---------------------------------------------------------------------------


def _drain_bank(env, room, amount: float) -> str:
    """Real, ledger-backed drain used only to create a bank shortfall fixture."""
    with env.use_room(room):
        create_account("external:drain", owner_type="external", initial_cash=0.0)
        service = ContractService(SqliteEventStore())
        terms = {
            "rules": [
                {
                    "rule_id": "r_fixture_drain",
                    "schedule": {"type": "once"},
                    "condition": True,
                    "actions": {
                        "transfers": [
                            {
                                "from": "project:bank",
                                "to": "external:drain",
                                "asset_type": "CASH",
                                "symbol": "CASH",
                                "quantity": float(amount),
                            }
                        ]
                    },
                }
            ],
            "default_policy": {"params": {"min_fill_ratio": 1.0}},
        }
        cid = service.create_contract(
            kind="RULES",
            title="fixture: unrelated bank outflow before settlement",
            terms=terms,
            parties=["user:bank", "external:drain"],
            required_signers=["user:bank", "external:drain"],
            actor_id="user:bank",
            trigger_policy={
                "activate": {"actor_scope": "ANY_PARTY"},
                "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"},
            },
        )
        service.sign_contract(contract_id=cid, signer="user:bank")
        service.sign_contract(contract_id=cid, signer="external:drain")
        service.activate_contract(contract_id=cid, actor_id="user:bank")
        service.run_rules(contract_id=cid, actor_id="user:bank")
        return cid


def test_insufficient_bank_funds_defaults_closing_without_half_payment(env):
    room = env.room
    env.set_time(D1)
    start_state = env.start(room)
    _claim_all(env, room)
    _sign_activate_run(env, room, start_state["contracts"]["info"])
    env.set_time(D2_12)
    resolved = env.resolve(room)
    closing_id = resolved["contracts"]["closing"]
    repayment_id = resolved["contracts"]["repayment"]

    # Before the bank's own decision at 12:00 it saw 21 万; an unrelated real
    # outflow then leaves 19 万, below the 20 万 needed for loan + shipping fee.
    drain_id = _drain_bank(env, room, credits(2))
    _assert_balances(
        env,
        room,
        {"project:bank": credits(19), "external:drain": credits(2)},
        "after fixture drain",
    )
    _contract(env, room, drain_id)

    env.set_time(D2_15)
    _sign_activate(env, room, repayment_id)
    _sign_activate(env, room, closing_id)
    _run(env, room, closing_id)

    closing = _contract(env, room, closing_id)
    assert closing["status"] == "DEFAULTED"
    assert closing["rule_state"]["r_close"]["runs"] == 1
    assert "r_seller" not in closing["rule_state"]
    # No half payment: not even the 2 万 shipping fee or the right moved.
    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(62),
            "project:bank": credits(19),
            "project:logistics": 0.0,
            "project:broker": credits(11),
            "external:seller": 0.0,
            "external:drain": credits(2),
        },
        "after insufficient default",
    )
    right = _right(env, room, D2_15)
    assert right["holder_id"] == SLOT_HOLDER
    assert right["version"] == 1
    assert right["status"] == "ACTIVE"
    assert [e["event_type"] for e in _right_events(env, room)] == ["ISSUED"]
    assert _cash_ledger_rows(env, room) == sorted(
        [
            ("project:bank", -10000.0),
            ("project:broker", 10000.0),
            ("project:bank", -20000.0),
            ("external:drain", 20000.0),
        ]
    )

    # Retry is rejected; zero increment.
    resp = _post(env, room, f"/contracts/{closing_id}/run_rules", "user:bluegold", {"actor_id": "user:bluegold"})
    assert resp.status_code == 400 and "defaulted" in resp.json()["detail"]
    assert _contract(env, room, closing_id)["status"] == "DEFAULTED"

    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["outcome"]["project_succeeded"] is False
    assert final["outcome"]["old_project_loss_paid"] is True
    assert _contract(env, room, repayment_id)["status"] == "TERMINATED"
    assert _contract(env, room, closing_id)["status"] == "DEFAULTED"
    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(62),
            "project:bank": credits(15),
            "project:logistics": 0.0,
            "project:broker": credits(11),
            "external:seller": 0.0,
            "external:old_project": credits(4),
            "external:drain": credits(2),
            "external:repayment": credits(88),
        },
        "insufficient final",
    )
    assert _cash_ledger_rows(env, room) == sorted(
        [
            ("project:bank", -10000.0),
            ("project:broker", 10000.0),
            ("project:bank", -20000.0),
            ("external:drain", 20000.0),
            ("project:bank", -40000.0),
            ("external:old_project", 40000.0),
        ]
    )
    # Right was never transferred and no seller/loan payment exists.
    assert [e["event_type"] for e in _right_events(env, room)] == ["ISSUED"]
    assert not [r for r in _ledger(env, room) if r["account_id"] == "external:seller" and r["delta"] != 0]
    assert not [r for r in _ledger(env, room) if r["account_id"] == "project:bluegold" and r["delta"] != 0]


# ---------------------------------------------------------------------------
# 9. refusal: unsigned offers create no debt and no ghost right
# ---------------------------------------------------------------------------


def test_refusing_to_sign_closing_leaves_no_debt_or_ghost_right(env):
    room = env.room
    env.set_time(D1)
    start_state = env.start(room)
    _claim_all(env, room)
    _sign_activate_run(env, room, start_state["contracts"]["info"])
    env.set_time(D2_12)
    resolved = env.resolve(room)
    closing_id = resolved["contracts"]["closing"]
    repayment_id = resolved["contracts"]["repayment"]
    # The player refuses to sign the loan-repayment and closing contracts.
    assert _contract(env, room, closing_id)["status"] == "DRAFT"
    assert _contract(env, room, repayment_id)["status"] == "DRAFT"

    env.set_time(D2_15)
    right = _right(env, room, D2_15)
    assert right["holder_id"] == SLOT_HOLDER and right["version"] == 1 and right["status"] == "ACTIVE"

    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["outcome"]["project_succeeded"] is False
    assert final["outcome"]["old_project_loss_paid"] is True
    assert final["outcome"]["terminated_contracts"] == []
    # Unsigned offers stay as history: no activation, no obligation, no debt.
    assert _contract(env, room, closing_id)["status"] == "DRAFT"
    assert _contract(env, room, repayment_id)["status"] == "DRAFT"
    _assert_balances(
        env,
        room,
        {
            "project:bluegold": credits(62),
            "project:bank": credits(17),
            "project:logistics": 0.0,
            "project:broker": credits(11),
            "external:seller": 0.0,
            "external:old_project": credits(4),
            "external:repayment": credits(88),
        },
        "refusal final",
    )
    assert _cash_ledger_rows(env, room) == sorted(
        [
            ("project:bank", -10000.0),
            ("project:broker", 10000.0),
            ("project:bank", -40000.0),
            ("external:old_project", 40000.0),
        ]
    )
    assert [e["event_type"] for e in _right_events(env, room)] == ["ISSUED"]
    history = final["personal_history"]
    assert "未在截止前签齐并激活" in history["bluegold"]["review_text"]
    assert history["bluegold"]["refused"]
    assert "未放款" in history["bank"]["review_text"] or "未发生放款" in history["bank"]["review_text"]
    public_blob = _public_text(env, room) + "\n" + _chronicle_text(env, room)
    assert PUBLIC_RESULT_FAILURE_B in public_blob
    _assert_absent(public_blob, ("4 万", "旧项目", "普通客户", "3.5", *MARKERS.values()), "refusal public")


# ---------------------------------------------------------------------------
# Direct service-level guard: external branch does not feed bank decisions
# ---------------------------------------------------------------------------


def test_bank_policy_only_reads_visible_evidence():
    """The deterministic bank policy ignores the hidden branch and fallback offer."""
    fees = {
        "loan": LOAN_PRINCIPAL,
        "repayment": LOAN_REPAYMENT,
        "shipping_fee": SHIPPING_FEE,
        "info_fee": credits(1),
        "seller_price": SELLER_PRICE,
        "old_project_loss": OLD_PROJECT_LOSS,
        "next_day_inflow": NEXT_DAY_INFLOW,
    }
    service = BlueGoldScenarioService()
    # Same visible evidence, different hidden fallback offer -> same decision.
    base = dict(
        stage="resolve",
        own_cash=credits(21),
        own_old_project_loss=OLD_PROJECT_LOSS,
        initial_cash=credits(22),
        fees=fees,
        info_fee_paid=True,
        right_verification={"valid": True, "reason": "OK", "version": 1},
    )
    from ifrontier.services.bluegold import bank_decision, logistics_decision

    accept_view = logistics_decision(
        stage="resolve",
        right_visible=True,
        right_status="ACTIVE",
        shipping_fee_offer=SHIPPING_FEE,
        customer_offer=credits(1),
    )
    cheap_accept_view = logistics_decision(
        stage="resolve",
        right_visible=True,
        right_status="ACTIVE",
        shipping_fee_offer=SHIPPING_FEE,
        customer_offer=0.0,
    )
    d1 = bank_decision(logistics_decision_view=accept_view, **base)
    d2 = bank_decision(logistics_decision_view=cheap_accept_view, **base)
    assert d1["decision"] == d2["decision"] == "ACCEPT_LEND_AND_BEAR_FEES"
    assert "ordinary_customer_offer" not in json.dumps(d1["visible_evidence"], ensure_ascii=False)
    assert "customer_offer" not in json.dumps(d1["visible_evidence"], ensure_ascii=False)
    # No capacity evidence -> refuse regardless of hidden branch.
    refuse_view = logistics_decision(
        stage="resolve",
        right_visible=True,
        right_status="ACTIVE",
        shipping_fee_offer=SHIPPING_FEE,
        customer_offer=credits(3.5),
    )
    d3 = bank_decision(logistics_decision_view=refuse_view, **base)
    assert d3["decision"] == "REFUSE_LOAN"
    assert d3["visible_evidence"]["capacity_verified"] is False
    # A bank with cash below loan + shipping fee refuses even with valid capacity.
    poor = dict(base)
    poor["own_cash"] = credits(19)
    d4 = bank_decision(logistics_decision_view=accept_view, **poor)
    assert d4["decision"] == "REFUSE_LOAN"
    assert d4["visible_evidence"]["cash_covers_loan_and_shipping_fee"] is False


# ---------------------------------------------------------------------------
# 设计13 复核反例 / 次日时点 / 跨步骤恢复 / 两种融资安排
# ---------------------------------------------------------------------------


def _legal_transfer(
    env,
    room,
    *,
    from_account: str,
    to_account: str,
    amount: float,
    actor: str = "user:bluegold",
    title: str = "independent payment",
):
    """A real contract settlement used to move funds for a counterexample."""
    with env.use_room(room):
        service = ContractService(SqliteEventStore())
        # The fixture's `actor` signs as a party, and every payer account's
        # controller also signs its own outgoing leg (project:* -> user:*,
        # external:* -> itself) so the transfer is a lawful authorized payment.
        parties = [actor]
        required_signers = [actor]
        for controller in sorted(account_controller_actors(from_account)):
            if controller not in parties:
                parties.append(controller)
            if controller not in required_signers:
                required_signers.append(controller)
        cid = service.create_contract(
            kind="CUSTOM",
            title=title,
            terms={
                "transfers": [
                    {
                        "from": from_account,
                        "to": to_account,
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": amount,
                    }
                ]
            },
            parties=parties,
            required_signers=required_signers,
            actor_id=actor,
        )
        for signer in required_signers:
            service.sign_contract(contract_id=cid, signer=signer)
        service.activate_contract(contract_id=cid, actor_id=actor)
        service.settle_contract(contract_id=cid, actor_id=actor)
    return cid


def _prepare_resolved(env, room, *, pay_info: bool = False, **start_kwargs):
    env.set_time(D1)
    env.start(room, **start_kwargs)
    _claim_all(env, room)
    if pay_info:
        info = _find_contract(env.player_contracts("user:bluegold", room), "预警情报交易")
        _sign_activate_run(env, room, info["contract_id"])
    env.set_time(D2_12)
    env.resolve(room)
    env.set_time(D2_15)
    contracts = env.player_contracts("user:bluegold", room)
    return {
        "repayment": _find_contract(contracts, "次日偿还"),
        "closing": _find_contract(contracts, "一揽子交割"),
        "loan": (
            _find_contract(contracts, "独立借款")
            if str(start_kwargs.get("financing_mode") or "entrusted") == "independent"
            else None
        ),
    }


def _complete_b1_closing(env, room) -> None:
    env.set_time(D1)
    env.start(room)
    _claim_all(env, room)
    info = _find_contract(env.player_contracts("user:bluegold", room), "预警情报交易")
    _sign_activate_run(env, room, info["contract_id"])
    env.set_time(D2_12)
    env.resolve(room)
    env.set_time(D2_15)
    contracts = env.player_contracts("user:bluegold", room)
    repayment = _find_contract(contracts, "次日偿还")
    closing = _find_contract(contracts, "一揽子交割")
    _sign_activate(env, room, repayment["contract_id"])
    _sign_activate(env, room, closing["contract_id"])
    _run(env, room, closing["contract_id"])


def test_closing_does_not_advance_loan_when_buyer_is_short(env):
    """设计13 反例：蓝金只有 61 万时不得先放款再让卖方收款失败。"""
    room = env.room
    env.set_time(D1)
    env.start(room)
    _claim_all(env, room)
    _legal_transfer(
        env,
        room,
        from_account=PROJECT_ACCOUNTS["bluegold"],
        to_account="external:customer",
        amount=credits(1),
        actor="user:bluegold",
    )
    env.set_time(D2_12)
    env.resolve(room)
    env.set_time(D2_15)
    contracts = env.player_contracts("user:bluegold", room)
    repayment = _find_contract(contracts, "次日偿还")
    closing = _find_contract(contracts, "一揽子交割")
    _sign_activate(env, room, repayment["contract_id"])
    _sign_activate(env, room, closing["contract_id"])
    _run(env, room, closing["contract_id"])

    assert _cash(PROJECT_ACCOUNTS["bluegold"]) == pytest.approx(credits(61))
    assert _cash(PROJECT_ACCOUNTS["bank"]) == pytest.approx(credits(22))
    assert _cash(SELLER_ACCOUNT) == pytest.approx(0.0)
    assert _cash(PROJECT_ACCOUNTS["logistics"]) == pytest.approx(0.0)
    right = _right(env, room, D2_15)
    assert right["holder_id"] == SLOT_HOLDER and right["version"] == 1
    closing_rec = _contract(env, room, closing["contract_id"])
    assert closing_rec["status"] == "DEFAULTED"
    assert closing_rec["rule_state"]["r_close"]["runs"] == 1


def test_unrelated_cash_cannot_trigger_repayment_without_settled_funding(env):
    """设计13 反例：交割/放款未成立时，另一个账户的 88 万不能触发还款。"""
    room = env.room
    contracts = _prepare_resolved(env, room)
    _legal_transfer(
        env,
        room,
        from_account=REPAYMENT_ACCOUNT,
        to_account=PROJECT_ACCOUNTS["bluegold"],
        amount=credits(26),
        actor="user:bank",
    )
    assert _cash(PROJECT_ACCOUNTS["bluegold"]) == pytest.approx(credits(88))
    _sign_activate(env, room, contracts["repayment"]["contract_id"])
    _run(env, room, contracts["repayment"]["contract_id"])

    assert _cash(PROJECT_ACCOUNTS["bluegold"]) == pytest.approx(credits(88))
    assert _cash(PROJECT_ACCOUNTS["bank"]) == pytest.approx(credits(22))
    assert _contract(env, room, contracts["repayment"]["contract_id"])["rule_state"] == {}


def test_closing_cannot_pay_seller_when_repayment_promise_is_still_draft(env):
    """设计13 反例：蓝金已有 80 万但还款合约仍 DRAFT 时，不能只让卖方收款。"""
    room = env.room
    env.set_time(D1)
    env.start(room)
    _claim_all(env, room)
    _legal_transfer(
        env,
        room,
        from_account=REPAYMENT_ACCOUNT,
        to_account=PROJECT_ACCOUNTS["bluegold"],
        amount=credits(18),
        actor="user:bank",
    )
    env.set_time(D2_12)
    env.resolve(room)
    env.set_time(D2_15)
    contracts = env.player_contracts("user:bluegold", room)
    repayment = _find_contract(contracts, "次日偿还")
    closing = _find_contract(contracts, "一揽子交割")
    _sign_activate(env, room, closing["contract_id"])
    _run(env, room, closing["contract_id"])

    assert _contract(env, room, repayment["contract_id"])["status"] == "DRAFT"
    assert _cash(PROJECT_ACCOUNTS["bluegold"]) == pytest.approx(credits(80))
    assert _cash(SELLER_ACCOUNT) == pytest.approx(0.0)
    assert _cash(PROJECT_ACCOUNTS["bank"]) == pytest.approx(credits(22))
    assert _contract(env, room, closing["contract_id"])["rule_state"] == {}


def test_seller_prefunding_is_not_mistaken_for_closing_success(env):
    """设计13 反例：卖方原本已有余额不能被当作本次交割已收款。"""
    room = env.room
    env.set_time(D1)
    env.start(room)
    _claim_all(env, room)
    _legal_transfer(
        env,
        room,
        from_account=REPAYMENT_ACCOUNT,
        to_account=SELLER_ACCOUNT,
        amount=credits(80),
        actor="user:bank",
    )
    env.set_time(D2_12)
    env.resolve(room)
    env.set_time(D3_12)
    final = env.next_day(room)

    assert _cash(SELLER_ACCOUNT) == pytest.approx(credits(80))
    assert final["outcome"]["project_succeeded"] is False
    assert final["outcome"]["seller_received"] == 0.0
    assert final["outcome"]["seller_paid"] == 0.0


def test_amend_and_update_terms_rejected_after_contract_is_active(env):
    """设计13 反例：签后改价不能把已生效条款改成新付款路径。"""
    room = env.room
    with env.use_room(room):
        service = ContractService(SqliteEventStore())
        cid = service.create_contract(
            kind="CUSTOM",
            title="signed price",
            terms={"clauses": ["price=10"], "v": 1},
            parties=["user:bluegold", "user:bank"],
            required_signers=["user:bluegold", "user:bank"],
            actor_id="user:bluegold",
        )
        service.sign_contract(contract_id=cid, signer="user:bluegold")
        service.sign_contract(contract_id=cid, signer="user:bank")
        service.activate_contract(contract_id=cid, actor_id="user:bluegold")
        with pytest.raises(ValueError, match="amendments require"):
            service.create_proposal(
                contract_id=cid,
                proposal_type="AMEND",
                proposer="user:bluegold",
                details={"terms": {"v": 2}},
            )
        with pytest.raises(ValueError, match="cannot be modified"):
            service.update_contract_terms(
                contract_id=cid,
                terms={"v": 999},
                actor_id="user:bluegold",
            )
    with env.use_room(room):
        assert "price=10" in get_contract_record(cid).terms_json


def test_next_day_waits_for_next_day_at_not_deadline(env):
    """设计13：不得在第二天 16 时提前取得第三天 12 时的外部回款。"""
    room = env.room
    env.set_time(D1)
    env.start(room)
    _claim_all(env, room)
    env.set_time(D2_12)
    env.resolve(room)
    env.set_time(DEADLINE)
    resp = env.admin_post("/admin/bluegold/next-day", room)
    assert resp.status_code == 400
    env.set_time("2026-12-18T11:59:59+00:00")
    resp = env.admin_post("/admin/bluegold/next-day", room)
    assert resp.status_code == 400
    env.set_time(D3_12)
    resp = env.admin_post("/admin/bluegold/next-day", room)
    assert resp.status_code == 200

    room2 = env.new_room()
    env.set_time(D1)
    env.start(room2)
    _claim_all(env, room2)
    env.set_time(D2_12)
    env.resolve(room2)
    env.set_time("2026-12-18T12:00:01+00:00")
    resp = env.admin_post("/admin/bluegold/next-day", room2)
    assert resp.status_code == 200


def test_paused_clock_blocks_next_day_even_when_real_time_passes(env, monkeypatch):
    """设计13：暂停时现实时间越过 next_day_at，经济时钟未到仍不得结算。"""
    from datetime import datetime, timedelta, timezone

    from ifrontier.app import room_meta as room_meta_module
    from ifrontier.services.game_time import pause_room_clock, resume_room_clock

    room = env.room
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "true")
    monkeypatch.setenv("IF_GAME_EPOCH_UTC", D1)
    monkeypatch.setenv("IF_GAME_TIME_SPEED_MULTIPLIER", "1")
    monkeypatch.setenv("IF_SECONDS_PER_GAME_DAY", "86400")
    monkeypatch.setenv("IF_HOLIDAY_EVERY_DAYS", "0")
    monkeypatch.setenv("IF_HOLIDAY_LENGTH_DAYS", "0")
    env.set_time(D1)
    room_meta_module.create_or_update_room_meta(
        room_id=room, player_id="user:bluegold", name="paused bluegold"
    )
    env.start(room)
    _claim_all(env, room)
    env.set_time(D2_12)
    env.resolve(room)
    env.set_time(D2_15)

    from datetime import datetime as _dt

    pause_room_clock(
        room_id=room, real_now_utc=_dt.fromisoformat(D2_15)
    )
    monkeypatch.setenv("IF_GAME_NOW_UTC", "2026-12-18T13:00:00+00:00")
    resp = env.admin_post("/admin/bluegold/next-day", room)
    assert resp.status_code == 400

    resume_room_clock(
        room_id=room, real_now_utc=_dt.fromisoformat("2026-12-18T13:00:00+00:00")
    )
    # Logical time stays at D2 15:00; advance real time by the active remainder
    # (21 hours) so logical time reaches D3 12:00 exactly.
    monkeypatch.setenv("IF_GAME_NOW_UTC", "2026-12-19T10:00:00+00:00")
    resp = env.admin_post("/admin/bluegold/next-day", room)
    assert resp.status_code == 200


@pytest.mark.parametrize("fail_on_call", [1, 2])
def test_next_day_recovers_from_crash_before_or_after_inflow(env, monkeypatch, fail_on_call):
    """设计13：外部 88 万到账前后中断，重试不得二次创建经济义务。"""
    room = env.room
    _complete_b1_closing(env, room)
    env.set_time(D3_12)
    with env.use_room(room):
        service = BlueGoldScenarioService()
        original_save = service._save_state
        calls = {"n": 0}

        def flaky_save(state):
            calls["n"] += 1
            if calls["n"] == fail_on_call:
                raise RuntimeError("simulated state-save crash")
            return original_save(state)

        service._save_state = flaky_save
        with pytest.raises(RuntimeError, match="simulated state-save crash"):
            service.next_day()
        if fail_on_call == 1:
            assert _cash(REPAYMENT_ACCOUNT) == pytest.approx(NEXT_DAY_INFLOW)
            assert _cash(PROJECT_ACCOUNTS["bluegold"]) == pytest.approx(0.0)
        else:
            assert _cash(REPAYMENT_ACCOUNT) == pytest.approx(0.0)
            assert _cash(PROJECT_ACCOUNTS["bluegold"]) == pytest.approx(NEXT_DAY_INFLOW)

    final = env.next_day(room)
    assert final["phase"] == "finalized"
    assert final["outcome"]["project_succeeded"] is True
    _assert_balances(env, room, _b1_expected_final(), "retry after crash")
    with env.use_room(room):
        rows = get_connection().execute(
            "SELECT delta FROM ledger_entries WHERE account_id = ? AND asset_type = 'CASH'",
            (REPAYMENT_ACCOUNT,),
        ).fetchall()
        assert sum(float(r["delta"]) for r in rows) == pytest.approx(-NEXT_DAY_INFLOW)


def test_independent_loan_and_entrusted_payment_have_same_success_balance(env):
    room = env.new_room()
    contracts = _prepare_resolved(env, room, pay_info=True, financing_mode="independent")
    loan = contracts["loan"]
    assert loan is not None
    _sign_activate_run(env, room, loan["contract_id"])
    with env.use_room(room):
        assert _cash(PROJECT_ACCOUNTS["bluegold"]) == pytest.approx(credits(80))
    _sign_activate(env, room, contracts["repayment"]["contract_id"])
    _sign_activate(env, room, contracts["closing"]["contract_id"])
    _run(env, room, contracts["closing"]["contract_id"])
    env.set_time(D3_12)
    final = env.next_day(room)

    assert final["outcome"]["project_succeeded"] is True
    _assert_balances(env, room, _b1_expected_final(), "independent loan B1 final")
    assert _contract(env, room, loan["contract_id"])["status"] == "SETTLED"
    assert _contract(env, room, contracts["closing"]["contract_id"])["status"] == "SETTLED"
    # Loan was disbursed before the purchase, not as a side effect of it.
    with env.use_room(room):
        assert _cash_ledger_rows(env, room).count(("project:bluegold", 180000.0)) == 1


def test_same_slot_failure_differs_between_entrusted_and_independent_financing(env):
    """设计13 §5.4：同一初态、同一船期失效事实对照两种融资方式。"""
    entrusted_room = env.new_room()
    entrusted = _prepare_resolved(env, entrusted_room, pay_info=True)
    env.set_time(DEADLINE)
    _sign_activate(env, entrusted_room, entrusted["repayment"]["contract_id"])
    _sign_activate(env, entrusted_room, entrusted["closing"]["contract_id"])
    _run(env, entrusted_room, entrusted["closing"]["contract_id"])
    with env.use_room(entrusted_room):
        entrusted_balances = {
            "bluegold": _cash(PROJECT_ACCOUNTS["bluegold"]),
            "bank": _cash(PROJECT_ACCOUNTS["bank"]),
            "seller": _cash(SELLER_ACCOUNT),
            "logistics": _cash(PROJECT_ACCOUNTS["logistics"]),
        }
    assert _contract(env, entrusted_room, entrusted["closing"]["contract_id"])["status"] == "DEFAULTED"
    assert entrusted["loan"] is None
    with env.use_room(entrusted_room):
        assert _cash(PROJECT_ACCOUNTS["bluegold"]) == pytest.approx(credits(62))
        assert _cash(PROJECT_ACCOUNTS["bank"]) == pytest.approx(credits(21))
        assert _cash(SELLER_ACCOUNT) == pytest.approx(0.0)

    independent_room = env.new_room()
    independent = _prepare_resolved(
        env, independent_room, pay_info=True, financing_mode="independent"
    )
    loan = independent["loan"]
    assert loan is not None
    env.set_time(DEADLINE)
    _sign_activate_run(env, independent_room, loan["contract_id"])
    _sign_activate(env, independent_room, independent["repayment"]["contract_id"])
    _sign_activate(env, independent_room, independent["closing"]["contract_id"])
    _run(env, independent_room, independent["closing"]["contract_id"])

    assert _contract(env, independent_room, independent["closing"]["contract_id"])["status"] == "DEFAULTED"
    assert _contract(env, independent_room, loan["contract_id"])["status"] == "SETTLED"
    with env.use_room(independent_room):
        assert _cash(PROJECT_ACCOUNTS["bluegold"]) == pytest.approx(credits(80))
        assert _cash(PROJECT_ACCOUNTS["bank"]) == pytest.approx(credits(3))
        assert _cash(SELLER_ACCOUNT) == pytest.approx(0.0)
        assert _cash(PROJECT_ACCOUNTS["logistics"]) == pytest.approx(0.0)
    assert _contract(env, independent_room, independent["repayment"]["contract_id"])["status"] == "ACTIVE"
    assert entrusted_balances == {
        "bluegold": credits(62),
        "bank": credits(21),
        "seller": 0.0,
        "logistics": 0.0,
    }


def test_public_chronicle_requires_explicit_public_flag(env):
    room = env.new_room()
    env.set_time(D1)
    env.start(room)
    with env.use_room(room):
        service = BlueGoldScenarioService()
        state = service._load_state()
        assert state is not None
        state["chronicle"].append({"seq": 99, "at": D1, "kind": "legacy", "text": "UNMARKED-LEAK"})
        state["chronicle"].append(
            {"seq": 100, "at": D1, "kind": "private", "text": "PRIVATE-NOTE", "public": False}
        )
        service._save_state(state)
    chronicle = env.chronicle(room)
    texts = [entry["text"] for entry in chronicle["entries"]]
    assert "UNMARKED-LEAK" not in texts
    assert "PRIVATE-NOTE" not in texts
    assert any("蓝金矿业公开征集" in text for text in texts)


def test_late_closing_uses_actual_event_time_not_clamped_deadline(env):
    room = env.room
    env.set_time(D1)
    env.start(room)
    _claim_all(env, room)
    env.set_time(D2_12)
    env.resolve(room)
    env.set_time(D2_15)
    contracts = env.player_contracts("user:bluegold", room)
    repayment = _find_contract(contracts, "次日偿还")
    closing = _find_contract(contracts, "一揽子交割")
    _sign_activate(env, room, repayment["contract_id"])
    _sign_activate(env, room, closing["contract_id"])
    env.set_time("2026-12-17T17:00:00+00:00")
    _run(env, room, closing["contract_id"])
    assert _contract(env, room, closing["contract_id"])["status"] == "DEFAULTED"
    env.set_time(D3_12)
    final = env.next_day(room)
    assert final["outcome"]["project_succeeded"] is False
    closing_entries = [
        entry for entry in env.chronicle(room)["entries"] if entry["kind"] == "closing"
    ]
    assert len(closing_entries) == 1
    assert closing_entries[0]["at"] == "2026-12-17T17:00:00+00:00"
