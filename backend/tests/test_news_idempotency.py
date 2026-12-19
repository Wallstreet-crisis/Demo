"""Business idempotency for keyed news REST writes and correlated broadcasts.

Every test runs against a real isolated SQLite room (``tmp_path`` +
``room_id_var``) with strict player-token authentication enabled.  The suite
distinguishes:

* retrying one request (same key, actor, endpoint, payload) -> first result,
  no second charge/quota/event/delivery/publication;
* a legitimate second operation (different key, same content) -> really runs
  again under the endpoint's existing cost and permission rules;
* reusing one key with a different payload -> 409 without side effects;
* legacy unkeyed requests -> unchanged behaviour;
* failures before commit -> key released and retry succeeds;
* crash windows -> claim lease takeover or post-commit replay, never a second
  charge;
* correlated ``NewsService.broadcast_variant`` -> no second broadcast event,
  delivery or public-feed timestamp move; uncorrelated calls keep legacy
  behaviour.
"""

from __future__ import annotations

import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest


@pytest.fixture(autouse=True)
def _legacy_news_timing(monkeypatch):
    from news_time_legacy import pin_legacy

    pin_legacy(monkeypatch)
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import api, room_engine
from ifrontier.app.main import app
from ifrontier.app.room_meta import RoomGameSettings, create_or_update_room_meta
from ifrontier.infra.sqlite import db, idempotency as idem, news as news_db, schema
from ifrontier.infra.sqlite.db import close_connection, get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services.news import NewsService

ALICE = "user:idem:alice"
BOB = "user:idem:bob"
CAROL = "user:idem:carol"
ADMIN_TOKEN = "news-idem-admin-token"

PURCHASE_ENDPOINT = "POST /news/store/purchase"
MUTATE_ENDPOINT = "POST /news/variants/mutate"
EMIT_ENDPOINT = "POST /news/variants/emit"
PROPAGATE_ENDPOINT = "POST /news/propagate"
BROADCAST_ENDPOINT = "POST /news/broadcast"
SUPPRESS_ENDPOINT = "POST /news/suppress"
GRANT_ENDPOINT = "POST /news/ownership/grant"
TRANSFER_ENDPOINT = "POST /news/ownership/transfer"


# ---------------------------------------------------------------------------
# Fixture / helpers
# ---------------------------------------------------------------------------


def _claim_token(client: TestClient, room: str, actor: str) -> str:
    resp = client.post("/auth/claim", json={"actor_id": actor}, headers={"X-Room-Id": room})
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    room = f"news-idem-{uuid4().hex[:10]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    monkeypatch.setattr(api._commonbot_emergency_runner, "maybe_react", lambda **kwargs: [])
    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(tmp_path / "global_studio.db"))
    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"news-idem-secret-{uuid4().hex}")
    # The legacy world-operator routes (chains/start, tick, suppress) require
    # the admin token under strict player auth.
    monkeypatch.setenv("IF_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("IF_NEWS_MUTATE_CASH_PER_CHAR", "0.5")
    # P2 billing: keep the legacy linear rate for these idempotency tests so
    # the charge for a 4-unit edit is 0.5 * 4 = 2.0 (the old expected amount),
    # while cumulative progress and server-side quoting still apply.
    monkeypatch.setenv("IF_NEWS_MUTATION_GROWTH_RATIO", "1.0")
    monkeypatch.delenv("IF_NEWS_MUTATION_FIRST_CHAR_CASH", raising=False)
    monkeypatch.setenv("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY", "1.0")
    monkeypatch.setenv("IF_NEWS_PROPAGATE_MUTATION_MULT", "0.0")
    monkeypatch.delenv("IF_IDEMPOTENCY_CLAIM_LEASE_SECONDS", raising=False)

    token = db.room_id_var.set(room)
    try:
        schema.init_schema()
        # P2/E server-quoted store: pin this room's one RUMOR quote to 1000 so
        # these idempotency tests keep their historical 1000-per-purchase
        # accounting; the client `price_cash` is now only a maximum budget and
        # the server quote is the transacted price.
        create_or_update_room_meta(
            room,
            "host",
            name="news idem test room",
            game_settings=RoomGameSettings(
                news_store_items=[
                    {
                        "kind": "RUMOR",
                        "price_cash": 1000.0,
                        # The server-quoted item's text becomes the root
                        # version text (legacy `initial_text` is not an allowed
                        # content override any more).  "base" keeps the later
                        # "abcd" rewrite at 4 visible units = 2.0 at the
                        # linear 0.5 rate these tests pin.
                        "description": "base",
                        "requires_symbols": False,
                        "trigger_mode": "IMMEDIATE",
                        "tags": [],
                        "rarity": "COMMON",
                        "enabled": True,
                    }
                ]
            ),
        )
        for actor, cash in ((ALICE, 100_000.0), (BOB, 100_000.0), (CAROL, 100_000.0)):
            create_account(actor, owner_type="user", initial_cash=cash)
            news_db.create_user(actor)
    finally:
        db.room_id_var.reset(token)

    client = TestClient(app)
    base_headers = {"X-Room-Id": room}
    tokens = {actor: _claim_token(client, room, actor) for actor in (ALICE, BOB, CAROL)}

    def auth(actor: str, *, key: str | None = None) -> dict[str, str]:
        headers = {**base_headers, "X-Player-Token": tokens[actor]}
        if key is not None:
            headers["Idempotency-Key"] = key
        return headers

    def admin_auth(actor: str = ALICE, *, key: str | None = None) -> dict[str, str]:
        headers = auth(actor, key=key)
        headers["X-Admin-Token"] = ADMIN_TOKEN
        return headers

    # Keep the room context for direct DB assertions in the test body.
    token = db.room_id_var.set(room)
    try:
        yield SimpleNamespace(
            client=client,
            room=room,
            headers=base_headers,
            auth=auth,
            admin_auth=admin_auth,
            tokens=tokens,
            tmp_path=tmp_path,
        )
    finally:
        close_connection(room)
        db.room_id_var.reset(token)


def _buy_body(buyer: str, price: float = 1000.0, **overrides):
    body = {
        "buyer_user_id": buyer,
        "kind": "RUMOR",
        "price_cash": float(price),
        "symbols": ["BLUEGOLD"],
        "tags": ["idem"],
        "initial_text": "idempotent purchase text",
    }
    body.update(overrides)
    return body


def _post(
    env,
    path: str,
    body: dict,
    *,
    actor: str = ALICE,
    key: str | None = None,
    header: bool = True,
    admin: bool = False,
):
    headers = env.admin_auth(actor) if admin else env.auth(actor)
    if key is not None:
        if header:
            headers["Idempotency-Key"] = key
        else:
            body = {**body, "request_id": key}
    return env.client.post(path, json=body, headers=headers)


def _count(sql: str, params: tuple = ()) -> int:
    row = get_connection().execute(sql, params).fetchone()
    return int(row[0]) if row is not None else 0


def _table_count(table: str, where: str = "", params: tuple = ()) -> int:
    sql = f"SELECT COUNT(*) FROM {table}"
    if where:
        sql += f" WHERE {where}"
    return _count(sql, params)


def _events(event_type: str, where: str = "", params: tuple = ()) -> int:
    alias = "EventType." + event_type.replace(".", "_").upper()
    sql = "SELECT COUNT(*) FROM events WHERE event_type IN (?, ?)"
    args: list[object] = [event_type, alias]
    if where:
        sql += f" AND {where}"
        args.extend(params)
    return _count(sql, tuple(args))


def _feed() -> list[tuple[str, str]]:
    return [(str(record.variant_id), str(record.published_at)) for record in news_db.list_news(limit=100)]


def _purchase(env, *, buyer: str = ALICE, price: float = 1000.0, key: str | None = None, **overrides):
    resp = _post(env, "/news/store/purchase", _buy_body(buyer, price, **overrides), actor=buyer, key=key)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _inbox(env, actor: str):
    resp = env.client.get(f"/news/inbox/{actor}?limit=100", headers=env.auth(actor))
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


# ---------------------------------------------------------------------------
# 1. Purchase: replay, second purchase, conflict, scopes, validation
# ---------------------------------------------------------------------------


def test_purchase_keyed_replay_returns_first_result_and_second_key_buys_again(env):
    key = f"buy-{uuid4()}"
    body = _buy_body(ALICE, 1000.0)
    first = _post(env, "/news/store/purchase", body, key=key)
    assert first.status_code == 200, first.text
    assert first.headers.get("Idempotent-Replayed") is None
    first_body = first.json()
    assert first_body["card_id"] and first_body["variant_id"]
    assert first_body["chain_id"] is None

    assert float(get_snapshot(ALICE).cash) == pytest.approx(99_000.0)
    assert _table_count("news") == 2  # main card + root variant
    assert _table_count("news_deliveries") == 1
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 1
    assert _table_count("news_ownership", "card_id = ?", (first_body["card_id"],)) == 1
    assert _events("news.card_created") == 1
    assert _events("news.variant_emitted") == 1
    assert _events("news.delivered") == 1
    assert _events("news.ownership_granted") == 1
    assert idem.count_records() == 1
    inbox_before = _inbox(env, ALICE)
    assert [item["variant_id"] for item in inbox_before].count(first_body["variant_id"]) == 1

    # Retry with the same header key -> identical response, no second effect.
    retry = _post(env, "/news/store/purchase", body, key=key)
    assert retry.status_code == 200, retry.text
    assert retry.headers.get("Idempotent-Replayed") == "true"
    assert retry.json() == first_body
    assert float(get_snapshot(ALICE).cash) == pytest.approx(99_000.0)
    assert _table_count("news") == 2
    assert _table_count("news_deliveries") == 1
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 1
    assert _table_count("news_ownership") == 1
    assert _events("news.card_created") == 1
    assert _events("news.variant_emitted") == 1
    assert _events("news.delivered") == 1
    assert _events("news.ownership_granted") == 1
    assert idem.count_records() == 1
    assert len(_inbox(env, ALICE)) == len(inbox_before)

    # The same key carried in the body (no header) is the same request.
    body_retry = _post(env, "/news/store/purchase", body, key=key, header=False)
    assert body_retry.status_code == 200, body_retry.text
    assert body_retry.headers.get("Idempotent-Replayed") == "true"
    assert body_retry.json() == first_body
    assert float(get_snapshot(ALICE).cash) == pytest.approx(99_000.0)

    record = idem.get_record(actor=ALICE, endpoint=PURCHASE_ENDPOINT, request_key=key)
    expected_hash = idem.request_hash(
        api.NewsStorePurchaseRequest.model_validate(body).model_dump(mode="json")
    )
    assert record is not None
    assert record["state"] == "DONE"
    assert record["response_status"] == 200
    assert record["request_hash"] == expected_hash
    assert record["claim_token"]
    assert record["created_at"] and record["claimed_at"] and record["completed_at"]
    assert record["response_body"] == first_body
    assert record["response_summary"] == {
        "endpoint": PURCHASE_ENDPOINT,
        "actor": idem.canonical_actor(ALICE),
        "request_key": key,
        "status_code": 200,
        "kind": first_body["kind"],
        "buyer_user_id": first_body["buyer_user_id"],
        "card_id": first_body["card_id"],
        "variant_id": first_body["variant_id"],
        "chain_id": None,
    }

    # A different key with the same body is a legitimate second purchase.
    second = _post(env, "/news/store/purchase", body, key=f"buy2-{uuid4()}")
    assert second.status_code == 200, second.text
    assert second.headers.get("Idempotent-Replayed") is None
    second_body = second.json()
    assert second_body["card_id"] != first_body["card_id"]
    assert second_body["variant_id"] != first_body["variant_id"]
    assert float(get_snapshot(ALICE).cash) == pytest.approx(98_000.0)
    assert _table_count("news") == 4
    assert _table_count("news_deliveries") == 2
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 2
    assert _table_count("news_ownership") == 2
    assert _events("news.card_created") == 2
    assert _events("news.variant_emitted") == 2
    assert _events("news.delivered") == 2
    assert _events("news.ownership_granted") == 2
    assert idem.count_records() == 2


def test_same_key_with_different_payload_conflicts_and_scopes_are_actor_endpoint(env):
    key = f"conflict-{uuid4()}"
    # The root text is "base": the later "abcd" mutation is 4 visible units.
    first = _post(env, "/news/store/purchase", _buy_body(ALICE, 1000.0, initial_text="base"), key=key)
    assert first.status_code == 200, first.text
    first_body = first.json()
    cash_after_first = float(get_snapshot(ALICE).cash)

    # Same actor, endpoint and key, different payload -> explicit conflict.
    changed = _post(env, "/news/store/purchase", _buy_body(ALICE, 2000.0), key=key)
    assert changed.status_code == 409, changed.text
    assert "IDEMPOTENCY_KEY_CONFLICT" in changed.json()["detail"]
    assert float(get_snapshot(ALICE).cash) == pytest.approx(cash_after_first)
    assert _table_count("news") == 2
    assert _table_count("news_deliveries") == 1
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 1
    assert idem.count_records() == 1
    record = idem.get_record(actor=ALICE, endpoint=PURCHASE_ENDPOINT, request_key=key)
    assert record is not None and record["state"] == "DONE"
    assert record["response_summary"]["card_id"] == first_body["card_id"]

    # Same key from another actor is a separate scope and executes normally.
    bob = _post(env, "/news/store/purchase", _buy_body(BOB, 1000.0), actor=BOB, key=key)
    assert bob.status_code == 200, bob.text
    assert float(get_snapshot(BOB).cash) == pytest.approx(99_000.0)
    assert float(get_snapshot(ALICE).cash) == pytest.approx(cash_after_first)
    assert idem.count_records() == 2
    assert idem.get_record(actor=BOB, endpoint=PURCHASE_ENDPOINT, request_key=key)["state"] == "DONE"

    # Same key by the same actor on another endpoint is a separate scope too.
    mutate = _post(
        env,
        "/news/variants/mutate",
        {"parent_variant_id": first_body["variant_id"], "editor_id": ALICE, "new_text": "abcd"},
        key=key,
    )
    assert mutate.status_code == 200, mutate.text
    assert float(get_snapshot(ALICE).cash) == pytest.approx(cash_after_first - 2.0)
    assert idem.count_records() == 3

    # Client errors: disagreeing carriers and over-long keys are rejected.
    body = _buy_body(ALICE, 700.0)
    disagree = env.client.post(
        "/news/store/purchase",
        json={**body, "request_id": "body-key"},
        headers=env.auth(ALICE, key="header-key"),
    )
    assert disagree.status_code == 400, disagree.text
    assert "IDEMPOTENCY_KEY_CONFLICT" in disagree.json()["detail"]
    too_long = _post(env, "/news/store/purchase", body, key="x" * 201)
    assert too_long.status_code == 400, too_long.text
    assert "IDEMPOTENCY_KEY_INVALID" in too_long.json()["detail"]
    assert idem.count_records() == 3


# ---------------------------------------------------------------------------
# 2. Replay precedence, failure recovery and ledger/event consistency
# ---------------------------------------------------------------------------


def test_replay_precedes_bankruptcy_after_purchase_leaves_low_balance(env):
    dave = f"user:idem:dave:{uuid4().hex[:6]}"
    # Server quote is 1000; 3201 -> 2201 is below the 2720 survival line.
    create_account(dave, owner_type="user", initial_cash=3201.0)
    token = _claim_token(env.client, env.room, dave)
    headers = {"X-Room-Id": env.room, "X-Player-Token": token}
    key = f"low-{uuid4()}"
    body = _buy_body(dave, 2000.0)

    first = env.client.post(
        "/news/store/purchase", json=body, headers={**headers, "Idempotency-Key": key}
    )
    assert first.status_code == 200, first.text
    first_body = first.json()
    # The successful purchase leaves the buyer below the bankruptcy line.
    assert float(get_snapshot(dave).cash) == pytest.approx(2201.0)

    # The keyed retry replays even though a new request would now be refused.
    retry = env.client.post(
        "/news/store/purchase", json=body, headers={**headers, "Idempotency-Key": key}
    )
    assert retry.status_code == 200, retry.text
    assert retry.headers.get("Idempotent-Replayed") == "true"
    assert retry.json() == first_body
    assert float(get_snapshot(dave).cash) == pytest.approx(2201.0)
    assert _table_count("ledger_entries", "account_id = ?", (dave,)) == 1
    assert _table_count("news_deliveries", "to_player_id = ?", (dave,)) == 1

    # A new unkeyed request still hits the bankruptcy guard and spends nothing.
    fresh = env.client.post("/news/store/purchase", json=body, headers=headers)
    assert fresh.status_code == 403, fresh.text
    assert "PLAYER_BANKRUPT" in fresh.json()["detail"]
    assert float(get_snapshot(dave).cash) == pytest.approx(2201.0)
    assert _table_count("news") == 2


def test_failed_purchase_releases_key_and_retry_succeeds(env):
    frank = f"user:idem:frank:{uuid4().hex[:6]}"
    # Quote this room's RUMOR at 4000 so an ACTIVE Frank (3000) cannot pay it:
    # the purchase fails with insufficient cash, not the bankruptcy guard.
    create_or_update_room_meta(
        env.room,
        "host",
        name="news idem test room",
        game_settings=RoomGameSettings(
            news_store_items=[
                {
                    "kind": "RUMOR",
                    "price_cash": 4000.0,
                    "description": "base",
                    "requires_symbols": False,
                    "trigger_mode": "IMMEDIATE",
                    "tags": [],
                    "rarity": "COMMON",
                    "enabled": True,
                }
            ]
        ),
    )
    create_account(frank, owner_type="user", initial_cash=3000.0)
    token = _claim_token(env.client, env.room, frank)
    headers = {"X-Room-Id": env.room, "X-Player-Token": token}
    key = f"retry-{uuid4()}"
    body = _buy_body(frank, 5000.0)

    failed = env.client.post(
        "/news/store/purchase", json=body, headers={**headers, "Idempotency-Key": key}
    )
    assert failed.status_code == 400, failed.text
    assert "insufficient cash" in failed.json()["detail"]
    assert float(get_snapshot(frank).cash) == pytest.approx(3000.0)
    assert _table_count("news") == 0
    assert _table_count("ledger_entries") == 0
    # A failed attempt leaves neither a DONE nor a stuck IN_PROGRESS record.
    assert idem.get_record(actor=frank, endpoint=PURCHASE_ENDPOINT, request_key=key) is None
    assert idem.count_records() == 0

    conn = get_connection()
    with conn:
        conn.execute("UPDATE accounts SET cash = ? WHERE account_id = ?", (6000.0, frank))

    retried = env.client.post(
        "/news/store/purchase", json=body, headers={**headers, "Idempotency-Key": key}
    )
    assert retried.status_code == 200, retried.text
    assert retried.headers.get("Idempotent-Replayed") is None
    # Server quote 4000 (the 5000 is only a budget ceiling): 6000 - 4000 = 2000.
    assert float(get_snapshot(frank).cash) == pytest.approx(2000.0)
    assert _table_count("news") == 2
    assert _table_count("ledger_entries", "account_id = ?", (frank,)) == 1
    assert idem.get_record(actor=frank, endpoint=PURCHASE_ENDPOINT, request_key=key)["state"] == "DONE"


def test_mutate_replay_charges_once_and_second_key_charges_again(env):
    # Root "base" -> "abcd" is 4 visible units; at the linear 0.5 rate each
    # edit costs 2.0 and cumulative progress still advances (4 -> 8).
    purchased = _purchase(env, initial_text="base")
    parent = purchased["variant_id"]
    cash_before = float(get_snapshot(ALICE).cash)
    key = f"mutate-{uuid4()}"
    body = {"parent_variant_id": parent, "editor_id": ALICE, "new_text": "abcd"}
    assert cash_before == pytest.approx(99_000.0)
    assert _table_count("news") == 2
    assert _events("news.variant_mutated") == 0

    first = _post(env, "/news/variants/mutate", body, key=key)
    assert first.status_code == 200, first.text
    assert first.headers.get("Idempotent-Replayed") is None
    first_body = first.json()
    assert first_body["new_variant_id"] and first_body["new_variant_id"] != parent
    assert float(get_snapshot(ALICE).cash) == pytest.approx(cash_before - 2.0)
    assert _table_count("news") == 3
    assert _events("news.variant_mutated") == 1
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 2

    retry = _post(env, "/news/variants/mutate", body, key=key)
    assert retry.status_code == 200, retry.text
    assert retry.headers.get("Idempotent-Replayed") == "true"
    assert retry.json() == first_body
    assert float(get_snapshot(ALICE).cash) == pytest.approx(cash_before - 2.0)
    assert _table_count("news") == 3
    assert _events("news.variant_mutated") == 1
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 2

    # Legitimate second edit with another key: really runs and really charges.
    second = _post(env, "/news/variants/mutate", body, key=f"mutate2-{uuid4()}")
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert second_body["new_variant_id"] != first_body["new_variant_id"]
    assert float(get_snapshot(ALICE).cash) == pytest.approx(cash_before - 4.0)
    assert _table_count("news") == 4
    assert _events("news.variant_mutated") == 2
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 3

    # Reusing the first key with new text conflicts without charging again.
    conflict = _post(env, "/news/variants/mutate", {**body, "new_text": "other"}, key=key)
    assert conflict.status_code == 409, conflict.text
    assert "IDEMPOTENCY_KEY_CONFLICT" in conflict.json()["detail"]
    assert float(get_snapshot(ALICE).cash) == pytest.approx(cash_before - 4.0)
    assert _table_count("news") == 4


def test_mutate_failure_rolls_back_charge_and_retry_with_same_key_succeeds(env, monkeypatch):
    # Non-market card + root version seeded directly; a purchased holding is
    # single-owner inventory and the legacy grant route refuses to co-own it.
    news_service = NewsService(SqliteEventStore())
    card_id, _ = news_service.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "mutate rollback"},
        symbols=["BLUEGOLD"],
        tags=["idem"],
        actor_id=ALICE,
    )
    parent, _ = news_service.emit_variant(card_id=card_id, author_id=ALICE, text="base")
    news_service.grant_ownership(card_id=card_id, to_user_id=ALICE, granter_id="system")
    erin = f"user:idem:erin:{uuid4().hex[:6]}"
    # Make the 4-unit edit cost 4000 (p=1000 linear) so an ACTIVE Erin with
    # 3000 really fails with insufficient cash even though the client budget is
    # 4000; the budget is not the price.
    monkeypatch.setenv("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "1000")
    create_account(erin, owner_type="user", initial_cash=3000.0)
    token = _claim_token(env.client, env.room, erin)
    erin_headers = {"X-Room-Id": env.room, "X-Player-Token": token}
    # Erin must be able to read the parent version she rewrites (root of the
    # non-market card): grant her the card/root read relation as co-owner.
    grant = env.client.post(
        "/news/ownership/grant",
        json={"card_id": card_id, "to_user_id": erin, "granter_id": ALICE},
        headers=env.auth(ALICE),
    )
    assert grant.status_code == 200, grant.text
    key = f"mutate-retry-{uuid4()}"
    body = {
        "parent_variant_id": parent,
        "editor_id": erin,
        "new_text": "abcd",
        "spend_cash": 4000.0,
    }

    # First attempt: insufficient cash -> mutation, event and charge all absent.
    failed = env.client.post(
        "/news/variants/mutate", json=body, headers={**erin_headers, "Idempotency-Key": key}
    )
    assert failed.status_code == 400, failed.text
    assert "insufficient cash" in failed.json()["detail"]
    assert float(get_snapshot(erin).cash) == pytest.approx(3000.0)
    assert _table_count("news") == 2
    assert _events("news.variant_mutated") == 0
    assert _table_count("ledger_entries", "account_id = ?", (erin,)) == 0
    assert idem.get_record(actor=erin, endpoint=MUTATE_ENDPOINT, request_key=key) is None

    conn = get_connection()
    with conn:
        conn.execute("UPDATE accounts SET cash = ? WHERE account_id = ?", (5000.0, erin))

    # Same key + same payload now succeeds and charges the server quote (4000),
    # exactly once; the client budget is only a ceiling.  Top-up was 5000, so
    # the balance is 5000 - 4000 = 1000.
    retried = env.client.post(
        "/news/variants/mutate", json=body, headers={**erin_headers, "Idempotency-Key": key}
    )
    assert retried.status_code == 200, retried.text
    assert float(get_snapshot(erin).cash) == pytest.approx(1000.0)
    assert retried.json()["edit_units"] == 4
    assert abs(float(retried.json()["cost_cash"]) - 4000.0) < 1e-6
    assert _table_count("news") == 3
    assert _events("news.variant_mutated") == 1
    assert _table_count("ledger_entries", "account_id = ?", (erin,)) == 1

    # A later failure (bad parent) rolls the charge back atomically.
    with conn:
        conn.execute("UPDATE accounts SET cash = ? WHERE account_id = ?", (5000.0, erin))
    bad = env.client.post(
        "/news/variants/mutate",
        json={
            "parent_variant_id": "missing-variant",
            "editor_id": erin,
            "new_text": "abcd",
            "spend_cash": 100.0,
        },
        headers={**erin_headers, "Idempotency-Key": f"mutate-bad-{uuid4()}"},
    )
    # Missing and unauthorised parents share the same generic non-leaking 404.
    assert bad.status_code == 404, bad.text
    assert "parent variant not found" in bad.json()["detail"]
    assert float(get_snapshot(erin).cash) == pytest.approx(5000.0)
    assert _table_count("news") == 3
    assert _events("news.variant_mutated") == 1
    assert _table_count("ledger_entries", "account_id = ?", (erin,)) == 1


# ---------------------------------------------------------------------------
# 3. Propagate, suppress, emit
# ---------------------------------------------------------------------------


def test_propagate_replay_charges_once_and_new_key_charges_again(env):
    for follower in (BOB, CAROL):
        followed = env.client.post(
            "/social/follow",
            json={"follower_id": follower, "followee_id": ALICE},
            headers=env.auth(follower),
        )
        assert followed.status_code == 200, followed.text

    purchased = _purchase(env)
    variant_id = purchased["variant_id"]
    cash_before = float(get_snapshot(ALICE).cash)
    key = f"prop-{uuid4()}"
    body = {
        "variant_id": variant_id,
        "from_actor_id": ALICE,
        "visibility_level": "NORMAL",
        "spend_cash": 100.0,
        "limit": 2,
    }
    assert _table_count("news_deliveries") == 1  # purchase copy
    assert _events("news.delivered") == 1

    first = _post(env, "/news/propagate", body, key=key)
    assert first.status_code == 200, first.text
    assert first.headers.get("Idempotent-Replayed") is None
    assert first.json()["delivered"] == 2
    assert float(get_snapshot(ALICE).cash) == pytest.approx(cash_before - 2.0)
    assert _table_count("news_deliveries") == 3
    assert _table_count("news_deliveries", "delivery_reason = ?", ("PAID_PROMOTION",)) == 2
    assert _events("news.delivered") == 3
    assert _table_count("news_deliveries", "to_player_id = ?", (BOB,)) == 1
    assert _table_count("news_deliveries", "to_player_id = ?", (CAROL,)) == 1
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 2

    retry = _post(env, "/news/propagate", body, key=key)
    assert retry.status_code == 200, retry.text
    assert retry.headers.get("Idempotent-Replayed") == "true"
    assert retry.json() == first.json()
    assert float(get_snapshot(ALICE).cash) == pytest.approx(cash_before - 2.0)
    assert _table_count("news_deliveries") == 3
    assert _events("news.delivered") == 3
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 2

    # Different key, same content: paid promotion is repeatable by existing
    # rules, so it charges and delivers again.
    second = _post(env, "/news/propagate", body, key=f"prop2-{uuid4()}")
    assert second.status_code == 200, second.text
    assert second.json()["delivered"] == 2
    assert float(get_snapshot(ALICE).cash) == pytest.approx(cash_before - 4.0)
    assert _table_count("news_deliveries") == 5
    assert _table_count("news_deliveries", "delivery_reason = ?", ("PAID_PROMOTION",)) == 4
    assert _table_count("news_deliveries", "to_player_id = ?", (BOB,)) == 2
    assert _table_count("news_deliveries", "to_player_id = ?", (CAROL,)) == 2
    assert _events("news.delivered") == 5
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 3

    conflict = _post(env, "/news/propagate", {**body, "limit": 1}, key=key)
    assert conflict.status_code == 409, conflict.text
    assert "IDEMPOTENCY_KEY_CONFLICT" in conflict.json()["detail"]
    assert float(get_snapshot(ALICE).cash) == pytest.approx(cash_before - 4.0)
    assert _table_count("news_deliveries") == 5


def test_suppress_replay_adds_budget_and_event_once(env):
    # chains/start and suppress are operator/author actions under strict auth.
    started = env.client.post(
        "/news/chains/start",
        json={
            "kind": "RUMOR",
            "actor_id": ALICE,
            "t0_seconds": 60,
            "omen_interval_seconds": 10,
            "abort_probability": 0.0,
            "grant_count": 1,
            "seed": 7,
        },
        headers=env.admin_auth(ALICE),
    )
    assert started.status_code == 200, started.text
    chain_id = started.json()["chain_id"]

    def _budget():
        row = get_connection().execute(
            "SELECT suppression_budget_grants, suppression_budget_total FROM news_chains WHERE chain_id = ?",
            (chain_id,),
        ).fetchone()
        assert row is not None
        return int(row["suppression_budget_grants"]), float(row["suppression_budget_total"])

    assert _budget() == (0, 0.0)
    assert _events("news.propagation_suppressed") == 0
    key = f"suppress-{uuid4()}"
    body = {"actor_id": ALICE, "chain_id": chain_id, "spend_influence": 2.0, "scope": "chain"}

    first = _post(env, "/news/suppress", body, key=key, admin=True)
    assert first.status_code == 200, first.text
    assert first.headers.get("Idempotent-Replayed") is None
    first_body = first.json()
    assert _budget() == (2, 2.0)
    assert _events("news.propagation_suppressed") == 1

    retry = _post(env, "/news/suppress", body, key=key, admin=True)
    assert retry.status_code == 200, retry.text
    assert retry.headers.get("Idempotent-Replayed") == "true"
    assert retry.json() == first_body
    assert _budget() == (2, 2.0)
    assert _events("news.propagation_suppressed") == 1

    # Different key: existing rules add the suppression budget again.
    second = _post(env, "/news/suppress", body, key=f"suppress2-{uuid4()}", admin=True)
    assert second.status_code == 200, second.text
    assert second.json()["event_id"] != first_body["event_id"]
    assert _budget() == (4, 4.0)
    assert _events("news.propagation_suppressed") == 2

    conflict = _post(env, "/news/suppress", {**body, "spend_influence": 3.0}, key=key, admin=True)
    assert conflict.status_code == 409, conflict.text
    assert _budget() == (4, 4.0)
    assert _events("news.propagation_suppressed") == 2


def test_emit_variant_replay_creates_one_variant_and_event(env):
    # A parent-less emit is a free first root: use fresh empty cards (the old
    # purchase-then-emit setup would now be a refused free re-issue on a card
    # that already has a root).  Replay/different-key idempotency is unchanged.
    service = NewsService(SqliteEventStore())
    card_id, _ = service.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "emit idempotency"},
        symbols=["BLUEGOLD"],
        tags=["idem"],
        actor_id=ALICE,
    )
    second_card_id, _ = service.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "emit idempotency 2"},
        symbols=["BLUEGOLD"],
        tags=["idem"],
        actor_id=ALICE,
    )
    key = f"emit-{uuid4()}"
    body = {"card_id": card_id, "author_id": ALICE, "text": "extra variant"}
    variants_before = _table_count("news", "variant_id IS NOT NULL")
    events_before = _events("news.variant_emitted")

    first = _post(env, "/news/variants/emit", body, key=key)
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first.headers.get("Idempotent-Replayed") is None
    assert _table_count("news", "variant_id IS NOT NULL") == variants_before + 1
    assert _events("news.variant_emitted") == events_before + 1

    retry = _post(env, "/news/variants/emit", body, key=key)
    assert retry.status_code == 200, retry.text
    assert retry.headers.get("Idempotent-Replayed") == "true"
    assert retry.json() == first_body
    assert _table_count("news", "variant_id IS NOT NULL") == variants_before + 1
    assert _events("news.variant_emitted") == events_before + 1

    # Same card with a new key is now an intentional 409: the card already has
    # a root, so no second free root is created.
    same_card = _post(env, "/news/variants/emit", body, key=f"emit-same-{uuid4()}")
    assert same_card.status_code == 409, same_card.text
    assert "already has a published version" in same_card.json()["detail"]
    assert _table_count("news", "variant_id IS NOT NULL") == variants_before + 1
    assert _events("news.variant_emitted") == events_before + 1

    # A different key on a fresh card is a legitimate new first-root operation.
    second = _post(
        env,
        "/news/variants/emit",
        {**body, "card_id": second_card_id},
        key=f"emit2-{uuid4()}",
    )
    assert second.status_code == 200, second.text
    assert second.json()["variant_id"] != first_body["variant_id"]
    assert _table_count("news", "variant_id IS NOT NULL") == variants_before + 2
    assert _events("news.variant_emitted") == events_before + 2


# ---------------------------------------------------------------------------
# 4. Broadcast: request-key and correlation-id idempotency
# ---------------------------------------------------------------------------


def test_broadcast_replay_and_correlation_dedupe_skip_events_deliveries_and_bots(env, monkeypatch):
    # Broadcast idempotency uses an ordinary authored non-market card: a
    # default (disclose:false) market purchase can no longer be broadcast by
    # its buyer-as-author under the strict market disclosure rule.
    service = NewsService(SqliteEventStore())
    card_id, _ = service.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "broadcast idempotency"},
        symbols=["BLUEGOLD"],
        tags=["idem"],
        actor_id=ALICE,
    )
    variant_id, _ = service.emit_variant(
        card_id=card_id, author_id=ALICE, text="idempotent broadcast root"
    )
    service.grant_ownership(card_id=card_id, to_user_id=ALICE, granter_id="system")
    service.deliver_variant(
        variant_id=variant_id,
        to_player_id=ALICE,
        from_actor_id="system",
        visibility_level="NORMAL",
        delivery_reason="DIRECT",
    )
    calls: list[str] = []

    def _record_react(*, broadcast_event, force: bool = False):
        calls.append(str(broadcast_event.event_id))
        return []

    monkeypatch.setattr(api._commonbot_emergency_runner, "maybe_react", _record_react)

    concurrent_users = _table_count("news_users")
    assert concurrent_users == 3
    assert _table_count("news_deliveries") == 1  # initial copy
    assert _events("news.broadcasted") == 0

    corr1 = str(uuid4())
    key = f"broadcast-{uuid4()}"
    body = {
        "variant_id": variant_id,
        "actor_id": ALICE,
        "channel": "GLOBAL_MANDATORY",
        "visibility_level": "NORMAL",
        "limit_users": 100,
        "correlation_id": corr1,
    }

    first = _post(env, "/news/broadcast", body, key=key, admin=True)
    assert first.status_code == 200, first.text
    assert first.headers.get("Idempotent-Replayed") is None
    first_body = first.json()
    assert first_body["delivered"] == 3
    assert _table_count("news_deliveries") == 4
    assert _table_count("news_deliveries", "delivery_reason = ?", ("BROADCAST",)) == 3
    assert _events("news.broadcasted") == 1
    assert len(calls) == 1
    assert calls == [first_body["event_id"]]
    feed_after_first = _feed()
    assert len([entry for entry in feed_after_first if entry[0] == variant_id]) == 1

    # Same request key retry: first response, no new deliveries/event/bot run.
    retry = _post(env, "/news/broadcast", body, key=key, admin=True)
    assert retry.status_code == 200, retry.text
    assert retry.headers.get("Idempotent-Replayed") == "true"
    assert retry.json() == first_body
    assert _table_count("news_deliveries") == 4
    assert _events("news.broadcasted") == 1
    assert len(calls) == 1
    assert _feed() == feed_after_first

    # A new key but the same correlation id is the same broadcast: the service
    # skips it, keeps the first event/count and does not re-run WS/bots.
    same_correlation = _post(env, "/news/broadcast", body, key=f"broadcast-other-{uuid4()}", admin=True)
    assert same_correlation.status_code == 200, same_correlation.text
    assert same_correlation.headers.get("Idempotent-Replayed") is None
    assert same_correlation.json() == first_body
    assert _table_count("news_deliveries") == 4
    assert _events("news.broadcasted") == 1
    assert len(calls) == 1
    assert _feed() == feed_after_first

    # A different correlation is a legitimate new broadcast attempt.  Existing
    # rules keep BROADCAST deliveries non-repeatable per recipient, so only a
    # new broadcast event is appended (and the bot reaction runs for it).
    corr2 = str(uuid4())
    fresh = _post(
        env,
        "/news/broadcast",
        {**body, "correlation_id": corr2},
        key=f"broadcast-new-{uuid4()}", admin=True,
    )
    assert fresh.status_code == 200, fresh.text
    fresh_body = fresh.json()
    assert fresh_body["delivered"] == 0
    assert fresh_body["event_id"] != first_body["event_id"]
    assert _table_count("news_deliveries") == 4
    assert _events("news.broadcasted") == 2
    assert len(calls) == 2

    conflict = _post(env, "/news/broadcast", {**body, "channel": "LOCAL"}, key=key, admin=True)
    assert conflict.status_code == 409, conflict.text
    assert _table_count("news_deliveries") == 4
    assert _events("news.broadcasted") == 2


def test_service_broadcast_correlation_idempotent_across_reconnect_and_uncorrelated_legacy(env):
    service = NewsService(SqliteEventStore())
    card_id, _ = service.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "correlation idempotency"},
        symbols=["BLUEGOLD"],
        tags=["idem"],
        actor_id="system",
    )
    variant_id, _ = service.emit_variant(card_id=card_id, author_id="system", text="service broadcast")

    correlation = uuid4()
    first_count, first_event = service.broadcast_variant(
        variant_id=variant_id,
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id="system",
        correlation_id=correlation,
    )
    assert first_count == 3  # ALICE, BOB, CAROL in news_users
    deliveries_after_first = _table_count("news_deliveries")
    events_after_first = _events("news.broadcasted")
    scan_feed = _feed()
    assert [entry for entry in scan_feed if entry[0] == variant_id]

    # Simulate a process reconnect: drop the thread connection and use a new
    # NewsService instance against the same room file.
    close_connection(env.room)
    reopened = NewsService(SqliteEventStore())
    second_count, second_event = reopened.broadcast_variant(
        variant_id=variant_id,
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id="system",
        correlation_id=correlation,
    )
    assert second_count == first_count
    assert second_event.event_id == first_event.event_id
    assert second_event.payload == first_event.payload
    assert second_event.correlation_id == first_event.correlation_id
    assert _table_count("news_deliveries") == deliveries_after_first
    assert _events("news.broadcasted") == events_after_first
    assert _feed() == scan_feed  # public feed timestamp did not move

    # Different correlation: legitimate second broadcast event; BROADCAST
    # deliveries stay non-repeatable per recipient under the existing rules.
    third_count, third_event = reopened.broadcast_variant(
        variant_id=variant_id,
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id="system",
        correlation_id=uuid4(),
    )
    assert third_count == 0
    assert third_event.event_id != first_event.event_id
    assert _events("news.broadcasted") == events_after_first + 1
    assert _table_count("news_deliveries") == deliveries_after_first

    # Legacy calls without correlation_id keep the old "every call broadcasts"
    # behaviour: each call generates a fresh correlation and appends an event.
    count_a, event_a = reopened.broadcast_variant(
        variant_id=variant_id,
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id="system",
    )
    count_b, event_b = reopened.broadcast_variant(
        variant_id=variant_id,
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id="system",
    )
    assert count_a == 0 and count_b == 0
    assert event_a.event_id != event_b.event_id
    assert event_a.correlation_id != event_b.correlation_id
    assert _events("news.broadcasted") == events_after_first + 3
    assert _table_count("news_deliveries") == deliveries_after_first


# ---------------------------------------------------------------------------
# 5. Ownership grant / transfer
# ---------------------------------------------------------------------------


def test_ownership_grant_and_transfer_are_idempotent_per_key(env):
    card_a = _purchase(env)["card_id"]
    card_b = _purchase(env)["card_id"]
    assert _table_count("news_ownership", "card_id = ?", (card_a,)) == 1
    assert _events("news.ownership_granted") == 2

    # Legacy grant is for non-market cards.  A purchased holding is a
    # single-owner inventory item (news_inventory_instances row): the old grant
    # route must refuse to add a co-owner, and the sanctioned transfer below
    # moves holding + ownership together.
    news_service = NewsService(SqliteEventStore())
    grant_card, _ = news_service.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "grantable non-market card"},
        symbols=["BLUEGOLD"],
        tags=["idem"],
        actor_id=ALICE,
    )
    news_service.emit_variant(card_id=grant_card, author_id=ALICE, text="grantable root")
    news_service.grant_ownership(card_id=grant_card, to_user_id=ALICE, granter_id="system")
    assert _events("news.ownership_granted") == 3
    assert _table_count("news_ownership", "card_id = ?", (grant_card,)) == 1

    market_grant = _post(
        env,
        "/news/ownership/grant",
        {"card_id": card_a, "to_user_id": BOB, "granter_id": ALICE},
        key=f"market-grant-{uuid4()}",
    )
    assert market_grant.status_code in {400, 403, 409}, market_grant.text
    assert _table_count("news_ownership", "card_id = ?", (card_a,)) == 1
    assert _events("news.ownership_granted") == 3

    # Grant: same key replays; a different key is a legitimate re-grant.
    grant_key = f"grant-{uuid4()}"
    grant_body = {"card_id": grant_card, "to_user_id": BOB, "granter_id": ALICE}
    first_grant = _post(env, "/news/ownership/grant", grant_body, key=grant_key)
    assert first_grant.status_code == 200, first_grant.text
    assert first_grant.headers.get("Idempotent-Replayed") is None
    first_grant_body = first_grant.json()
    assert _table_count("news_ownership", "card_id = ?", (grant_card,)) == 2
    assert _table_count("news_ownership", "card_id = ? AND user_id = ?", (grant_card, BOB)) == 1
    assert _events("news.ownership_granted") == 4

    grant_retry = _post(env, "/news/ownership/grant", grant_body, key=grant_key)
    assert grant_retry.status_code == 200, grant_retry.text
    assert grant_retry.headers.get("Idempotent-Replayed") == "true"
    assert grant_retry.json() == first_grant_body
    assert _table_count("news_ownership", "card_id = ?", (grant_card,)) == 2
    assert _events("news.ownership_granted") == 4

    second_grant = _post(env, "/news/ownership/grant", grant_body, key=f"grant2-{uuid4()}")
    assert second_grant.status_code == 200, second_grant.text
    assert second_grant.json()["event_id"] != first_grant_body["event_id"]
    assert _table_count("news_ownership", "card_id = ?", (grant_card,)) == 2  # INSERT OR REPLACE
    assert _events("news.ownership_granted") == 5

    grant_conflict = _post(
        env, "/news/ownership/grant", {**grant_body, "to_user_id": CAROL}, key=grant_key
    )
    assert grant_conflict.status_code == 409, grant_conflict.text
    assert _events("news.ownership_granted") == 5

    # Transfer: first success is replayable even though the sender no longer
    # owns the card (a new unkeyed retry would fail with 400).
    transfer_key = f"transfer-{uuid4()}"
    transfer_body = {
        "card_id": card_b,
        "from_user_id": ALICE,
        "to_user_id": BOB,
        "transferred_by": ALICE,
    }
    assert _events("news.ownership_transferred") == 0
    first_transfer = _post(env, "/news/ownership/transfer", transfer_body, key=transfer_key)
    assert first_transfer.status_code == 200, first_transfer.text
    assert first_transfer.headers.get("Idempotent-Replayed") is None
    first_transfer_body = first_transfer.json()
    assert news_db.get_card_owner(card_b) == BOB
    assert _table_count("news_ownership", "card_id = ?", (card_b,)) == 1
    assert _events("news.ownership_transferred") == 1

    transfer_retry = _post(env, "/news/ownership/transfer", transfer_body, key=transfer_key)
    assert transfer_retry.status_code == 200, transfer_retry.text
    assert transfer_retry.headers.get("Idempotent-Replayed") == "true"
    assert transfer_retry.json() == first_transfer_body
    assert news_db.get_card_owner(card_b) == BOB
    assert _table_count("news_ownership", "card_id = ?", (card_b,)) == 1
    assert _events("news.ownership_transferred") == 1

    # Different key, same content: existing ownership rules apply and reject
    # because ALICE is no longer the owner; no record and no side effect.
    second_transfer_key = f"transfer2-{uuid4()}"
    second_transfer = _post(
        env, "/news/ownership/transfer", transfer_body, key=second_transfer_key
    )
    # Market-backed cards now move holding + ownership + credential as one
    # package through the inventory boundary.  Alice is no longer the owner,
    # so the repeat is refused with the inventory's non-leaking not-found
    # answer (404 INSTANCE_NOT_FOUND) instead of the old ownership-only 400.
    assert second_transfer.status_code in {400, 404, 409}, second_transfer.text
    assert "INSTANCE_NOT_FOUND" in second_transfer.json()["detail"] or "current owner not found" in second_transfer.json()["detail"]
    assert news_db.get_card_owner(card_b) == BOB
    assert _events("news.ownership_transferred") == 1
    assert _table_count("news_ownership", "card_id = ?", (card_b,)) == 1
    assert idem.get_record(
        actor=ALICE, endpoint="POST /news/ownership/transfer", request_key=second_transfer_key
    ) is None

    transfer_conflict = _post(
        env, "/news/ownership/transfer", {**transfer_body, "to_user_id": CAROL}, key=transfer_key
    )
    assert transfer_conflict.status_code == 409, transfer_conflict.text
    assert news_db.get_card_owner(card_b) == BOB
    assert _events("news.ownership_transferred") == 1


# ---------------------------------------------------------------------------
# 6. Concurrency, crash windows and legacy clients
# ---------------------------------------------------------------------------


def test_concurrent_same_key_purchase_executes_once_and_both_get_first_result(env, monkeypatch):
    real_spend = api.spend_cash

    def _slow_spend(**kwargs):
        time.sleep(0.2)  # widen the window so the second request waits on the key
        return real_spend(**kwargs)

    monkeypatch.setattr(api, "spend_cash", _slow_spend)

    key = f"concurrent-{uuid4()}"
    body = _buy_body(ALICE, 5000.0)
    headers = env.auth(ALICE, key=key)
    barrier = threading.Barrier(2)
    results: list[tuple[int, dict, str | None] | None] = [None, None]

    def _worker(index: int) -> None:
        client = TestClient(app)
        try:
            barrier.wait(timeout=10)
            response = client.post("/news/store/purchase", json=body, headers=headers)
            results[index] = (
                response.status_code,
                response.json(),
                response.headers.get("Idempotent-Replayed"),
            )
        finally:
            client.close()

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads)
    assert all(result is not None for result in results)

    statuses = [result[0] for result in results]
    bodies = [result[1] for result in results]
    replay_flags = [result[2] for result in results]
    assert statuses == [200, 200], results
    assert bodies[0] == bodies[1]
    assert sorted(flag is not None for flag in replay_flags) == [False, True]
    assert [flag for flag in replay_flags if flag is not None] == ["true"]

    # Exactly one charge, one card, one delivery and one idempotency record.
    # Server quote is 1000 (the 5000 in the request is only a budget ceiling).
    assert float(get_snapshot(ALICE).cash) == pytest.approx(99_000.0)
    assert _table_count("news") == 2
    assert _table_count("news_deliveries") == 1
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 1
    assert _events("news.card_created") == 1
    assert _events("news.delivered") == 1
    assert idem.count_records() == 1
    record = idem.get_record(actor=ALICE, endpoint=PURCHASE_ENDPOINT, request_key=key)
    assert record is not None and record["state"] == "DONE"
    assert record["response_summary"]["card_id"] == bodies[0]["card_id"]


def test_concurrent_same_key_different_payload_one_wins_one_conflicts(env, monkeypatch):
    real_spend = api.spend_cash

    def _slow_spend(**kwargs):
        time.sleep(0.2)
        return real_spend(**kwargs)

    monkeypatch.setattr(api, "spend_cash", _slow_spend)

    key = f"concurrent-conflict-{uuid4()}"
    bodies = [_buy_body(ALICE, 1000.0), _buy_body(ALICE, 2000.0)]
    headers = env.auth(ALICE, key=key)
    barrier = threading.Barrier(2)
    results: list[tuple[int, dict] | None] = [None, None]

    def _worker(index: int) -> None:
        client = TestClient(app)
        try:
            barrier.wait(timeout=10)
            response = client.post("/news/store/purchase", json=bodies[index], headers=headers)
            results[index] = (response.status_code, response.json())
        finally:
            client.close()

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads)
    assert all(result is not None for result in results)

    statuses = sorted(result[0] for result in results)
    assert statuses == [200, 409], results
    conflict = next(result for result in results if result[0] == 409)
    assert "IDEMPOTENCY_KEY_CONFLICT" in conflict[1]["detail"]

    # Only the winning payload executed; the loser left no side effect.  Both
    # payloads are only budget ceilings - the server quote (1000) is charged.
    winner_index = next(i for i, result in enumerate(results) if result[0] == 200)
    assert winner_index in (0, 1)
    assert float(get_snapshot(ALICE).cash) == pytest.approx(100_000.0 - 1000.0)
    assert _table_count("news") == 2
    assert _table_count("news_deliveries") == 1
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 1
    assert idem.count_records() == 1
    record = idem.get_record(actor=ALICE, endpoint=PURCHASE_ENDPOINT, request_key=key)
    assert record is not None and record["state"] == "DONE"


def test_post_commit_broadcast_failure_replays_after_reconnect_without_second_charge(env, monkeypatch):
    real_broadcast = api.hub.broadcast_many

    async def _crash_broadcast(*args, **kwargs):
        raise RuntimeError("simulated websocket outage after commit")

    monkeypatch.setattr(api.hub, "broadcast_many", _crash_broadcast)
    key = f"commit-crash-{uuid4()}"
    body = _buy_body(ALICE, 5000.0)
    failing_client = TestClient(app, raise_server_exceptions=False)
    try:
        crashed = failing_client.post(
            "/news/store/purchase", json=body, headers=env.auth(ALICE, key=key)
        )
    finally:
        failing_client.close()
    assert crashed.status_code == 500, crashed.text

    # Business effect and its replayable response committed atomically before
    # the WS fan-out failed.
    # Server quote is 1000 (the 5000 in the request is only a budget ceiling).
    assert float(get_snapshot(ALICE).cash) == pytest.approx(99_000.0)
    assert _table_count("news") == 2
    assert _table_count("news_deliveries") == 1
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 1
    record = idem.get_record(actor=ALICE, endpoint=PURCHASE_ENDPOINT, request_key=key)
    assert record is not None and record["state"] == "DONE"
    committed_card_id = record["response_summary"]["card_id"]

    monkeypatch.setattr(api.hub, "broadcast_many", real_broadcast)
    close_connection(env.room)  # simulate a service reconnect/restart

    retry = _post(env, "/news/store/purchase", body, key=key)
    assert retry.status_code == 200, retry.text
    assert retry.headers.get("Idempotent-Replayed") == "true"
    assert retry.json()["card_id"] == committed_card_id
    # Server quote is 1000 (the 5000 in the request is only a budget ceiling).
    assert float(get_snapshot(ALICE).cash) == pytest.approx(99_000.0)
    assert _table_count("news") == 2
    assert _table_count("news_deliveries") == 1
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 1
    assert _events("news.card_created") == 1
    assert _events("news.delivered") == 1


def test_finalize_failure_rolls_back_business_and_retry_charges_once(env, monkeypatch):
    real_finalize = idem.Guard.finalize
    calls = {"n": 0}

    def _flaky_finalize(self, response, *, status_code=200):
        calls["n"] += 1
        if calls["n"] == 1:
            raise idem.IdempotencyConflict("simulated idempotency response-store failure")
        return real_finalize(self, response, status_code=status_code)

    monkeypatch.setattr(idem.Guard, "finalize", _flaky_finalize)

    key = f"finalize-fail-{uuid4()}"
    body = _buy_body(ALICE, 5000.0)
    failed = _post(env, "/news/store/purchase", body, key=key)
    assert failed.status_code == 409, failed.text
    assert "simulated idempotency response-store failure" in failed.json()["detail"]

    # The response store failed inside the business transaction, so the
    # charge, card, delivery and events all rolled back with it.
    assert float(get_snapshot(ALICE).cash) == pytest.approx(100_000.0)
    assert _table_count("news") == 0
    assert _table_count("news_deliveries") == 0
    assert _table_count("ledger_entries") == 0
    assert _events("news.card_created") == 0
    assert _events("news.delivered") == 0
    assert idem.get_record(actor=ALICE, endpoint=PURCHASE_ENDPOINT, request_key=key) is None

    retry = _post(env, "/news/store/purchase", body, key=key)
    assert retry.status_code == 200, retry.text
    assert retry.headers.get("Idempotent-Replayed") is None
    # Server quote is 1000 (the 5000 in the request is only a budget ceiling).
    assert float(get_snapshot(ALICE).cash) == pytest.approx(99_000.0)
    assert _table_count("news") == 2
    assert _table_count("news_deliveries") == 1
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 1
    assert _events("news.card_created") == 1
    assert _events("news.delivered") == 1
    assert idem.get_record(actor=ALICE, endpoint=PURCHASE_ENDPOINT, request_key=key)["state"] == "DONE"
    assert calls["n"] == 2


def test_in_progress_claim_blocks_then_expired_claim_is_taken_over(env):
    key = f"takeover-{uuid4()}"
    body = _buy_body(ALICE, 5000.0)
    payload = api.NewsStorePurchaseRequest.model_validate(body).model_dump(mode="json")
    digest = idem.request_hash(payload)
    idem.init_idempotency_schema()
    conn = get_connection()
    now = datetime.now(timezone.utc).isoformat()
    with conn:
        conn.execute(
            "INSERT INTO request_idempotency (actor, endpoint, request_key, request_hash, "
            "claim_token, state, created_at, claimed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                idem.canonical_actor(ALICE),
                PURCHASE_ENDPOINT,
                key,
                digest,
                "dead-claim-token",
                idem.STATE_IN_PROGRESS,
                now,
                now,
            ),
        )

    # A live (unexpired) claim from another worker -> conflict/retry, no effect.
    blocked = _post(env, "/news/store/purchase", body, key=key)
    assert blocked.status_code == 409, blocked.text
    assert "IDEMPOTENCY_IN_PROGRESS" in blocked.json()["detail"]
    assert float(get_snapshot(ALICE).cash) == pytest.approx(100_000.0)
    assert _table_count("news") == 0
    assert _table_count("ledger_entries") == 0

    # After the claim lease expires, the retry takes the claim over and commits.
    with conn:
        conn.execute(
            "UPDATE request_idempotency SET claimed_at = ? WHERE actor = ? AND endpoint = ? AND request_key = ?",
            ("2020-01-01T00:00:00+00:00", idem.canonical_actor(ALICE), PURCHASE_ENDPOINT, key),
        )
    taken = _post(env, "/news/store/purchase", body, key=key)
    assert taken.status_code == 200, taken.text
    assert taken.headers.get("Idempotent-Replayed") is None
    # Server quote is 1000 (the 5000 in the request is only a budget ceiling).
    assert float(get_snapshot(ALICE).cash) == pytest.approx(99_000.0)
    assert _table_count("news") == 2
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 1
    record = idem.get_record(actor=ALICE, endpoint=PURCHASE_ENDPOINT, request_key=key)
    assert record is not None
    assert record["state"] == "DONE"
    assert record["claim_token"] != "dead-claim-token"
    assert record["response_summary"]["card_id"] == taken.json()["card_id"]

    # The takeover result is itself replayable.
    retry = _post(env, "/news/store/purchase", body, key=key)
    assert retry.status_code == 200
    assert retry.headers.get("Idempotent-Replayed") == "true"
    assert retry.json() == taken.json()
    # Server quote is 1000 (the 5000 in the request is only a budget ceiling).
    assert float(get_snapshot(ALICE).cash) == pytest.approx(99_000.0)


def test_legacy_requests_without_key_keep_repeat_semantics(env):
    body = _buy_body(ALICE, 1000.0)
    first = _post(env, "/news/store/purchase", body)
    second = _post(env, "/news/store/purchase", body)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["card_id"] != second.json()["card_id"]
    assert float(get_snapshot(ALICE).cash) == pytest.approx(98_000.0)
    assert _table_count("news") == 4
    assert _table_count("ledger_entries", "account_id = ?", (ALICE,)) == 2
    assert _table_count("news_deliveries") == 2
    assert idem.count_records() == 0

    # Blank keys are treated as "no key" (legacy path), not as a shared key.
    blank = env.client.post(
        "/news/store/purchase",
        json=body,
        headers={**env.auth(ALICE), "Idempotency-Key": "   "},
    )
    assert blank.status_code == 200, blank.text
    assert blank.headers.get("Idempotent-Replayed") is None
    assert float(get_snapshot(ALICE).cash) == pytest.approx(97_000.0)
    assert _table_count("news") == 6
    assert idem.count_records() == 0

    # Unkeyed broadcast keeps the legacy per-call broadcast event.  Use an
    # ordinary authored non-market card: the default disclose:false market
    # purchase above cannot be re-broadcast by its buyer-as-author under the
    # strict market disclosure rule.
    service = NewsService(SqliteEventStore())
    card_id, _ = service.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "legacy unkeyed broadcast"},
        symbols=["BLUEGOLD"],
        tags=["idem"],
        actor_id=ALICE,
    )
    variant_id, _ = service.emit_variant(
        card_id=card_id, author_id=ALICE, text="legacy unkeyed broadcast root"
    )
    no_key_body = {
        "variant_id": variant_id,
        "actor_id": ALICE,
        "channel": "GLOBAL_MANDATORY",
        "visibility_level": "NORMAL",
        "limit_users": 100,
    }
    b1 = _post(env, "/news/broadcast", no_key_body, admin=True)
    b2 = _post(env, "/news/broadcast", no_key_body, admin=True)
    assert b1.status_code == 200 and b2.status_code == 200
    assert b1.json()["event_id"] != b2.json()["event_id"]
    assert b1.json()["delivered"] == 3
    assert b2.json()["delivered"] == 0  # BROADCAST delivery stays non-repeatable
    assert _events("news.broadcasted") == 2
    assert idem.count_records() == 0


def test_failed_propagate_releases_key_and_retry_succeeds(env, monkeypatch):
    monkeypatch.setenv("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY", "3000.0")
    monkeypatch.setenv("IF_NEWS_PROPAGATE_MUTATION_MULT", "0.0")

    gina = f"user:idem:gina:{uuid4().hex[:6]}"
    create_account(gina, owner_type="user", initial_cash=5000.0)
    gina_token = _claim_token(env.client, env.room, gina)
    gina_headers = {"X-Room-Id": env.room, "X-Player-Token": gina_token}

    for follower in (ALICE, CAROL):
        followed = env.client.post(
            "/social/follow",
            json={"follower_id": follower, "followee_id": gina},
            headers=env.auth(follower),
        )
        assert followed.status_code == 200, followed.text

    purchased = env.client.post(
        "/news/store/purchase",
        json={"buyer_user_id": gina, "kind": "RUMOR", "price_cash": 1000.0, "symbols": ["BLUEGOLD"]},
        headers=gina_headers,
    )
    assert purchased.status_code == 200, purchased.text
    variant_id = purchased.json()["variant_id"]
    assert float(get_snapshot(gina).cash) == pytest.approx(4000.0)

    key = f"prop-retry-{uuid4()}"
    body = {
        "variant_id": variant_id,
        "from_actor_id": gina,
        "visibility_level": "NORMAL",
        "spend_cash": 9000.0,
        "limit": 2,
    }
    # Two deliveries at 3000 each = 6000 > 4000 cash: transaction rolls back.
    failed = env.client.post(
        "/news/propagate", json=body, headers={**gina_headers, "Idempotency-Key": key}
    )
    assert failed.status_code == 400, failed.text
    assert "insufficient cash" in failed.json()["detail"]
    assert float(get_snapshot(gina).cash) == pytest.approx(4000.0)
    assert _table_count("news_deliveries") == 1  # purchase copy only
    assert _table_count("news_deliveries", "delivery_reason = ?", ("PAID_PROMOTION",)) == 0
    assert _events("news.delivered") == 1
    assert _table_count("ledger_entries", "account_id = ?", (gina,)) == 1
    assert idem.get_record(actor=gina, endpoint=PROPAGATE_ENDPOINT, request_key=key) is None

    conn = get_connection()
    with conn:
        conn.execute("UPDATE accounts SET cash = ? WHERE account_id = ?", (10_000.0, gina))

    retried = env.client.post(
        "/news/propagate", json=body, headers={**gina_headers, "Idempotency-Key": key}
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["delivered"] == 2
    assert float(get_snapshot(gina).cash) == pytest.approx(4000.0)
    assert _table_count("news_deliveries") == 3
    assert _table_count("news_deliveries", "delivery_reason = ?", ("PAID_PROMOTION",)) == 2
    assert _events("news.delivered") == 3
    assert _table_count("ledger_entries", "account_id = ?", (gina,)) == 2
    assert idem.get_record(actor=gina, endpoint=PROPAGATE_ENDPOINT, request_key=key)["state"] == "DONE"
