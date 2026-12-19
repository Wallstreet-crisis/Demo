"""Legacy ``/news`` route permission-bypass audit under real player-token auth.

Each test runs against an isolated temporary room DB with ``IF_AUTH_REQUIRED=1``
and tokens from the real ``/auth/claim`` route.  Negative cases assert a 4xx and
no side effects (ownership/delivery/variant/event/feed/cash unchanged); positive
cases assert the legitimate flow still works without duplicate charges, and
that private derived text never leaks through the audited routes.
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from datetime import datetime, timezone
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
from ifrontier.app.ws import hub
from ifrontier.infra.sqlite import db, news as news_db, schema
from ifrontier.infra.sqlite.db import close_connection, get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.infra.sqlite.news import save_news
from ifrontier.services.news import NewsService

ALICE = "user:alice"
BOB = "user:bob"
CAROL = "user:carol"
MALLORY = "user:mallory"
ADMIN_TOKEN = "legacy-perm-admin-token"

GRANTED_EVENTS = ("news.ownership_granted", "EventType.NEWS_OWNERSHIP_GRANTED")
BROADCAST_EVENTS = ("news.broadcasted", "EventType.NEWS_BROADCASTED")
DELIVERED_EVENTS = ("news.delivered", "EventType.NEWS_DELIVERED")


@pytest.fixture
def env(tmp_path, monkeypatch):
    room = f"legacy-perm-{uuid4().hex[:10]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    # Never let a broadcast/delivery start a real bot/LLM reaction in tests.
    monkeypatch.setattr(api._commonbot_emergency_runner, "maybe_react", lambda **kw: [])
    monkeypatch.setattr(api._commonbot_emergency_runner, "react_to_delivery", lambda **kw: [])
    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(tmp_path / "global_studio.db"))
    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"legacy-perm-secret-{uuid4().hex}")
    monkeypatch.setenv("IF_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.delenv("IF_AUTH_TTL_SECONDS", raising=False)
    # Deterministic mutation/propagation billing: p=1, r=2.
    monkeypatch.setenv("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "1.0")
    monkeypatch.setenv("IF_NEWS_MUTATION_GROWTH_RATIO", "2.0")
    monkeypatch.delenv("IF_NEWS_MUTATE_CASH_PER_CHAR", raising=False)
    monkeypatch.setenv("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY", "1.0")
    monkeypatch.setenv("IF_NEWS_PROPAGATE_MUTATION_MULT", "0.0")
    monkeypatch.delenv("IF_NEWS_ALLOW_DIRECT_CREATE", raising=False)

    token = db.room_id_var.set(room)
    schema.init_schema()
    for actor, cash in (
        (ALICE, 100_000.0),
        (BOB, 100_000.0),
        (CAROL, 100_000.0),
        (MALLORY, 100_000.0),
    ):
        create_account(actor, owner_type="user", initial_cash=cash)
        news_db.create_user(actor)
    # One server-quoted room store item so the legacy purchase route can create
    # a real market-backed holding (and its single-owner inventory row).
    create_or_update_room_meta(
        room,
        "host",
        name="legacy permission test room",
        game_settings=RoomGameSettings(
            news_store_items=[
                {
                    "kind": "RUMOR",
                    "price_cash": 1000.0,
                    "description": "market server item",
                    "requires_symbols": False,
                    "trigger_mode": "IMMEDIATE",
                    "tags": [],
                    "rarity": "COMMON",
                    "enabled": True,
                }
            ]
        ),
    )

    client = TestClient(app)
    base_headers = {"X-Room-Id": room}
    tokens: dict[str, str] = {}

    def auth(actor: str) -> dict[str, str]:
        if actor not in tokens:
            resp = client.post(
                "/auth/claim", json={"actor_id": actor}, headers=base_headers
            )
            assert resp.status_code == 200, resp.text
            tokens[actor] = resp.json()["token"]
        return {**base_headers, "X-Player-Token": tokens[actor]}

    def admin() -> dict[str, str]:
        return {**base_headers, "X-Admin-Token": ADMIN_TOKEN}

    def admin_as(actor: str) -> dict[str, str]:
        return {**auth(actor), "X-Admin-Token": ADMIN_TOKEN}

    @contextmanager
    def use_room():
        token_here = db.room_id_var.set(room)
        try:
            yield
        finally:
            db.room_id_var.reset(token_here)

    def count(sql: str, params: tuple = ()) -> int:
        row = get_connection().execute(sql, params).fetchone()
        return int(row[0]) if row is not None else 0

    def query(sql: str, params: tuple = ()) -> list[dict]:
        return [dict(r) for r in get_connection().execute(sql, params).fetchall()]

    def event_count(types: tuple[str, ...], where: str = "", params: tuple = ()) -> int:
        marks = ",".join("?" for _ in types)
        sql = f"SELECT COUNT(*) FROM events WHERE event_type IN ({marks})"
        if where:
            sql += f" AND {where}"
        return count(sql, (*types, *params))

    def owner_rows(card_id: str) -> list[str]:
        return [
            str(r["user_id"])
            for r in query(
                "SELECT user_id FROM news_ownership WHERE card_id = ? ORDER BY user_id",
                (card_id,),
            )
        ]

    def table_exists(name: str) -> bool:
        return count(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ) > 0

    def cash(actor: str) -> float:
        return float(get_snapshot(actor).cash)

    def feed_text() -> str:
        resp = client.get("/news/public/feed", headers=base_headers)
        assert resp.status_code == 200, resp.text
        return resp.text

    def follow(*, follower: str, followee: str) -> None:
        resp = client.post(
            "/social/follow",
            json={"follower_id": follower, "followee_id": followee},
            headers=auth(follower),
        )
        assert resp.status_code == 200, resp.text

    def seed_card(
        *,
        publisher: str = ALICE,
        text: str = "root text",
        kind: str = "RUMOR",
        symbols: tuple[str, ...] = ("BLUEGOLD",),
        tags: tuple[str, ...] = (),
        grant_to: str | None = None,
        deliver_to: tuple[str, ...] = (),
        reason: str = "DIRECT",
        visibility: str = "NORMAL",
    ) -> tuple[str, str]:
        """Create a real card+root version directly through the service layer."""
        svc = NewsService(SqliteEventStore())
        card_id, _ = svc.create_card(
            kind=kind,
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"direction": "UP", "secret_truth": f"HIDDEN-{uuid4().hex[:8]}"},
            symbols=list(symbols),
            tags=list(tags),
            actor_id=publisher,
        )
        variant_id, _ = svc.emit_variant(card_id=card_id, author_id=publisher, text=text)
        if grant_to is not None:
            svc.grant_ownership(card_id=card_id, to_user_id=grant_to, granter_id="system")
        for recipient in deliver_to:
            svc.deliver_variant(
                variant_id=variant_id,
                to_player_id=recipient,
                from_actor_id="system",
                visibility_level=visibility,
                delivery_reason=reason,
            )
        return card_id, variant_id

    def purchase_as(actor: str) -> dict:
        resp = client.post(
            "/news/store/purchase",
            json={
                "buyer_user_id": actor,
                "kind": "RUMOR",
                "price_cash": 100_000.0,
                "symbols": ["BLUEGOLD"],
                "tags": ["legacy"],
            },
            headers=auth(actor),
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    def deliver(variant_id: str, *, to: str, from_actor: str, reason: str = "DIRECT") -> None:
        NewsService(SqliteEventStore()).deliver_variant(
            variant_id=variant_id,
            to_player_id=to,
            from_actor_id=from_actor,
            visibility_level="NORMAL",
            delivery_reason=reason,
        )

    try:
        yield SimpleNamespace(
            room=room,
            tmp_path=tmp_path,
            client=client,
            base_headers=base_headers,
            auth=auth,
            admin=admin,
            admin_as=admin_as,
            use_room=use_room,
            count=count,
            query=query,
            event_count=event_count,
            owner_rows=owner_rows,
            table_exists=table_exists,
            cash=cash,
            feed_text=feed_text,
            follow=follow,
            seed_card=seed_card,
            purchase_as=purchase_as,
            deliver=deliver,
        )
    finally:
        for key in list(hub._channels):
            if key.startswith(f"room:{room}:"):
                hub._channels.pop(key, None)
        try:
            client.close()
        finally:
            close_connection(room)
            db.room_id_var.reset(token)


# --- 1. Read boundaries: inbox / ownership lists are bound to the token owner ---


def test_inbox_and_ownership_are_scoped_to_the_token_owner(env):
    secret = f"ALICE-PRIVATE-{uuid4().hex[:10]}"
    card_id, _variant = env.seed_card(
        publisher=ALICE, text=secret, deliver_to=(ALICE,), grant_to=ALICE
    )

    # Another player's token cannot read ALICE's inbox or ownership list.
    for path in (f"/news/inbox/{ALICE}", f"/news/ownership/{ALICE}"):
        resp = env.client.get(path, headers=env.auth(BOB))
        assert resp.status_code == 403, (path, resp.text)
        assert secret not in resp.text and card_id not in resp.text
    # Short/long identity aliases are still the same player's private data.
    assert env.client.get("/news/inbox/alice", headers=env.auth(BOB)).status_code == 403
    assert env.client.get("/news/ownership/alice", headers=env.auth(BOB)).status_code == 403
    # No token at all -> 401, never the content.
    anon = env.client.get(f"/news/inbox/{ALICE}", headers=env.base_headers)
    assert anon.status_code == 401 and secret not in anon.text

    # The owner still reads their own inbox and ownership.
    own_inbox = env.client.get(f"/news/inbox/{ALICE}", headers=env.auth(ALICE))
    assert own_inbox.status_code == 200 and secret in own_inbox.text
    own_cards = env.client.get(f"/news/ownership/{ALICE}", headers=env.auth(ALICE))
    assert own_cards.status_code == 200 and card_id in own_cards.json()["cards"]
    # BOB's own inbox never receives ALICE's private version.
    bob_inbox = env.client.get(f"/news/inbox/{BOB}", headers=env.auth(BOB))
    assert bob_inbox.status_code == 200 and secret not in bob_inbox.text


# --- 2. Ownership grant: must be the actual owner/publisher and token-bound ---


def test_ownership_grant_requires_current_owner_and_token(env):
    card_id, _ = env.seed_card(publisher=ALICE, text="owned root", grant_to=ALICE)
    granted_before = env.event_count(GRANTED_EVENTS)

    # BOB neither owns nor published the card; a self-addressed grant must fail.
    resp = env.client.post(
        "/news/ownership/grant",
        json={"card_id": card_id, "to_user_id": BOB, "granter_id": BOB},
        headers=env.auth(BOB),
    )
    assert 400 <= resp.status_code < 500, resp.text
    assert env.owner_rows(card_id) == [ALICE]
    assert env.event_count(GRANTED_EVENTS) == granted_before

    # Spoofing the real owner as granter is stopped by the token boundary.
    spoof = env.client.post(
        "/news/ownership/grant",
        json={"card_id": card_id, "to_user_id": BOB, "granter_id": ALICE},
        headers=env.auth(BOB),
    )
    assert spoof.status_code == 403, spoof.text
    assert env.owner_rows(card_id) == [ALICE]
    assert env.event_count(GRANTED_EVENTS) == granted_before

    # A card with no owner cannot be claimed by an arbitrary player either.
    orphan_card, _ = env.seed_card(publisher="system", text="orphan root")
    assert env.owner_rows(orphan_card) == []
    orphan = env.client.post(
        "/news/ownership/grant",
        json={"card_id": orphan_card, "to_user_id": BOB, "granter_id": BOB},
        headers=env.auth(BOB),
    )
    assert 400 <= orphan.status_code < 500, orphan.text
    assert env.owner_rows(orphan_card) == []

    # Unknown card ids are refused without rows/events.
    ghost = env.client.post(
        "/news/ownership/grant",
        json={"card_id": str(uuid4()), "to_user_id": BOB, "granter_id": ALICE},
        headers=env.auth(ALICE),
    )
    assert 400 <= ghost.status_code < 500, ghost.text
    assert env.event_count(GRANTED_EVENTS) == granted_before

    # The real owner may still grant a non-market card; the co-owner is added.
    ok = env.client.post(
        "/news/ownership/grant",
        json={"card_id": card_id, "to_user_id": CAROL, "granter_id": ALICE},
        headers=env.auth(ALICE),
    )
    assert ok.status_code == 200, ok.text
    assert set(env.owner_rows(card_id)) == {ALICE, CAROL}
    assert env.event_count(GRANTED_EVENTS) == granted_before + 1


# --- 3. Black-market interplay: a purchased (inventory-backed) card is single-owner ---


def test_market_card_cannot_be_coowned_via_legacy_grant(env):
    purchased = env.purchase_as(ALICE)
    card_id = purchased["card_id"]
    assert env.count(
        "SELECT COUNT(*) FROM news_inventory_instances WHERE card_id = ?", (card_id,)
    ) == 1
    assert env.owner_rows(card_id) == [ALICE]
    granted_before = env.event_count(GRANTED_EVENTS)

    # Even the current owner may not create a co-owner through the legacy grant.
    owner_grant = env.client.post(
        "/news/ownership/grant",
        json={"card_id": card_id, "to_user_id": BOB, "granter_id": ALICE},
        headers=env.auth(ALICE),
    )
    assert 400 <= owner_grant.status_code < 500, owner_grant.text
    assert env.owner_rows(card_id) == [ALICE]
    assert env.event_count(GRANTED_EVENTS) == granted_before

    # A non-owner cannot attach themselves either.
    bob_grant = env.client.post(
        "/news/ownership/grant",
        json={"card_id": card_id, "to_user_id": BOB, "granter_id": BOB},
        headers=env.auth(BOB),
    )
    assert 400 <= bob_grant.status_code < 500, bob_grant.text
    assert env.owner_rows(card_id) == [ALICE]
    assert env.event_count(GRANTED_EVENTS) == granted_before

    # The sanctioned path still works: inventory transfer moves ownership and
    # the holding together, leaving exactly one owner.
    xfer = env.client.post(
        "/news/ownership/transfer",
        json={
            "card_id": card_id,
            "from_user_id": ALICE,
            "to_user_id": BOB,
            "transferred_by": ALICE,
        },
        headers=env.auth(ALICE),
    )
    assert xfer.status_code == 200, xfer.text
    assert env.owner_rows(card_id) == [BOB]
    assert env.count(
        "SELECT COUNT(*) FROM news_inventory_instances WHERE card_id = ? AND owner_id = ?",
        (card_id, BOB),
    ) == 1

    # The new owner still cannot branch ownership through legacy grant.
    bob_owner_grant = env.client.post(
        "/news/ownership/grant",
        json={"card_id": card_id, "to_user_id": CAROL, "granter_id": BOB},
        headers=env.auth(BOB),
    )
    assert 400 <= bob_owner_grant.status_code < 500, bob_owner_grant.text
    assert env.owner_rows(card_id) == [BOB]


def test_ownership_writes_refuse_out_players(env):
    """A bankrupt/spectator player cannot move or grant cards through the
    legacy ownership routes (market-backed and non-market alike)."""
    card_id, _ = env.seed_card(publisher=ALICE, text="owned root", grant_to=ALICE)
    market_card = env.purchase_as(ALICE)["card_id"]
    with env.use_room():
        conn = get_connection()
        with conn:
            conn.execute(
                "UPDATE accounts SET cash = 100, status = 'BANKRUPT' WHERE account_id = ?",
                (ALICE,),
            )

    for cid in (card_id, market_card):
        resp = env.client.post(
            "/news/ownership/transfer",
            json={
                "card_id": cid,
                "from_user_id": ALICE,
                "to_user_id": BOB,
                "transferred_by": ALICE,
            },
            headers=env.auth(ALICE),
        )
        assert resp.status_code == 403, (cid, resp.text)
        assert env.owner_rows(cid) == [ALICE]
    assert env.count(
        "SELECT COUNT(*) FROM news_inventory_instances WHERE card_id = ? AND owner_id = ?",
        (market_card, ALICE),
    ) == 1

    grant = env.client.post(
        "/news/ownership/grant",
        json={"card_id": card_id, "to_user_id": BOB, "granter_id": ALICE},
        headers=env.auth(ALICE),
    )
    assert grant.status_code == 403, grant.text
    assert env.owner_rows(card_id) == [ALICE]


# --- 4. Parent-linked emit: read permission + billed rewrite, no free issuance ---


def test_parent_linked_emit_requires_read_and_is_billed_once(env):
    secret = f"PRIVATE-ROOT-{uuid4().hex[:8]}"
    card_id, private_variant = env.seed_card(
        publisher=ALICE, text=secret, deliver_to=(ALICE,), grant_to=ALICE
    )
    variants_before = env.count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL")
    events_before = env.event_count(("news.variant_emitted", "EventType.NEWS_VARIANT_EMITTED"))

    # BOB cannot read the private parent: parent-linked emit is refused with no
    # new variant, no charge and no text echo.
    bob_cash = env.cash(BOB)
    denied = env.client.post(
        "/news/variants/emit",
        json={
            "card_id": card_id,
            "author_id": BOB,
            "text": "BOB-FREE-REWRITE",
            "parent_variant_id": private_variant,
        },
        headers=env.auth(BOB),
    )
    assert 400 <= denied.status_code < 500, denied.text
    assert "BOB-FREE-REWRITE" not in denied.text
    assert env.cash(BOB) == pytest.approx(bob_cash)
    assert env.count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == variants_before
    assert env.event_count(("news.variant_emitted", "EventType.NEWS_VARIANT_EMITTED")) == events_before

    # Parent-less emit on someone else's card is not a free issuance bypass.
    free_issue = env.client.post(
        "/news/variants/emit",
        json={"card_id": card_id, "author_id": BOB, "text": "BOB-FREE-ISSUE"},
        headers=env.auth(BOB),
    )
    assert 400 <= free_issue.status_code < 500, free_issue.text
    assert env.count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == variants_before
    assert env.cash(BOB) == pytest.approx(bob_cash)

    # ALICE can read her root: the parent-linked emit is a billed rewrite.
    alice_cash = env.cash(ALICE)
    key = f"emit-{uuid4()}"
    body = {
        "card_id": card_id,
        "author_id": ALICE,
        "text": secret + "!",
        "parent_variant_id": private_variant,
        "request_id": key,
    }
    first = env.client.post("/news/variants/emit", json=body, headers=env.auth(ALICE))
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["billed"] is True
    assert first_body["depth"] == 1
    assert first_body["edit_units"] == 1
    assert first_body["cost_cash"] == pytest.approx(1.0)
    assert env.cash(ALICE) == pytest.approx(alice_cash - 1.0)
    assert env.count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == variants_before + 1

    # Replaying the same key returns the first result without a second charge.
    replay = env.client.post("/news/variants/emit", json=body, headers=env.auth(ALICE))
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json() == first_body
    assert env.cash(ALICE) == pytest.approx(alice_cash - 1.0)
    assert env.count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == variants_before + 1


# --- 5. Broadcast: only the author / root owner-publisher may publish; a private recipient cannot turn someone else's private version into a global broadcast ---


def test_private_recipient_cannot_broadcast_secret(env):
    secret = f"PRIVATE-ROOT-{uuid4().hex[:10]}"
    card_id, private_variant = env.seed_card(publisher=ALICE, text=secret, deliver_to=(BOB,), grant_to=ALICE)

    def broadcast(variant_id: str, actor: str):
        return env.client.post(
            "/news/broadcast",
            json={"variant_id": variant_id, "actor_id": actor, "channel": "GLOBAL_MANDATORY", "visibility_level": "NORMAL"},
            headers=env.auth(actor),
        )

    # BOB legitimately received a private copy and can read it...
    assert secret in env.client.get(f"/news/inbox/{BOB}", headers=env.auth(BOB)).text
    # ...but may not publish ALICE's private version to the whole room.
    feed_before = env.feed_text()
    broadcasts_before = env.event_count(BROADCAST_EVENTS)
    deliveries_before = env.count("SELECT COUNT(*) FROM news_deliveries")
    denied = broadcast(private_variant, BOB)
    assert 400 <= denied.status_code < 500, denied.text
    assert secret not in denied.text
    assert env.feed_text() == feed_before
    assert env.event_count(BROADCAST_EVENTS) == broadcasts_before
    assert env.count("SELECT COUNT(*) FROM news_deliveries") == deliveries_before
    assert secret not in env.client.get("/news/public/feed", headers=env.base_headers).text
    assert secret not in env.client.get(f"/news/inbox/{CAROL}", headers=env.auth(CAROL)).text

    # A version BOB can read admits no disclosure right either: an unparented
    # second root by ALICE (not delivered) also cannot be broadcast by BOB.
    _hidden_card, hidden_id = env.seed_card(publisher=ALICE, text=f"HIDDEN-ONLY-ALICE-{uuid4().hex[:8]}", grant_to=ALICE)
    hidden = broadcast(hidden_id, BOB)
    assert 400 <= hidden.status_code < 500, hidden.text
    assert env.event_count(BROADCAST_EVENTS) == broadcasts_before

    # ALICE (author, publisher and owner) may still publish her own version.
    ok = broadcast(private_variant, ALICE)
    assert ok.status_code == 200, ok.text
    assert ok.json()["delivered"] == 0
    assert env.event_count(BROADCAST_EVENTS) == broadcasts_before
    assert env.event_count(("news.listed",)) == 1
    assert secret in env.client.get("/news/public/feed", headers=env.base_headers).text


def test_card_owner_cannot_broadcast_a_private_derived_version(env):
    # ALICE's root is privately delivered to BOB; BOB rewrites it (paid) and
    # keeps the derived version private.  Root ownership/publisher does not
    # open the derived chain.
    card_id, root_variant = env.seed_card(
        publisher=ALICE, text="BASE", deliver_to=(BOB,), grant_to=ALICE
    )
    mutated = env.client.post(
        "/news/variants/mutate",
        json={"parent_variant_id": root_variant, "editor_id": BOB, "new_text": "BASE-HIDDEN"},
        headers=env.auth(BOB),
    )
    assert mutated.status_code == 200, mutated.text
    derived = mutated.json()["new_variant_id"]
    derived_text = "BASE-HIDDEN"
    # BOB keeps the derived version privately (delivered only to himself).
    env.deliver(derived, to=BOB, from_actor=BOB)
    # BOB (author) can read it; ALICE (root owner/publisher) cannot.
    assert derived_text in env.client.get(f"/news/inbox/{BOB}", headers=env.auth(BOB)).text
    assert derived_text not in env.client.get(f"/news/inbox/{ALICE}", headers=env.auth(ALICE)).text

    feed_before = env.feed_text()
    broadcasts_before = env.event_count(BROADCAST_EVENTS)
    deliveries_before = env.count("SELECT COUNT(*) FROM news_deliveries")
    denied = env.client.post(
        "/news/broadcast",
        json={
            "variant_id": derived,
            "actor_id": ALICE,
            "channel": "GLOBAL_MANDATORY",
            "visibility_level": "NORMAL",
        },
        headers=env.auth(ALICE),
    )
    assert 400 <= denied.status_code < 500, denied.text
    assert derived_text not in denied.text
    assert env.feed_text() == feed_before
    assert env.event_count(BROADCAST_EVENTS) == broadcasts_before
    assert env.count("SELECT COUNT(*) FROM news_deliveries") == deliveries_before

    # BOB as the author may publish his own version.
    ok = env.client.post(
        "/news/broadcast",
        json={
            "variant_id": derived,
            "actor_id": BOB,
            "channel": "GLOBAL_MANDATORY",
            "visibility_level": "NORMAL",
        },
        headers=env.auth(BOB),
    )
    assert ok.status_code == 200, ok.text
    assert derived_text in env.client.get("/news/public/feed", headers=env.base_headers).text


def test_player_disclosure_broadcast_is_a_public_report_not_a_formal_seal(env):
    """A player-authored version that *looks* like a formal disclosure (card
    kind DISCLOSURE + formal-source tags) stays an ordinary public report when
    broadcast: no formal issuance credential and no world fact are created."""
    fake_text = f"FAKE-FORMAL-DISCLOSURE-{uuid4().hex[:8]}"
    card_id, variant_id = env.seed_card(
        publisher=BOB,
        kind="DISCLOSURE",
        text=fake_text,
        tags=("company_disclosure", "world_fact:demo"),
        grant_to=BOB,
    )
    if env.table_exists("news_issuances"):
        assert env.count(
            "SELECT COUNT(*) FROM news_issuances WHERE card_id = ?", (card_id,)
        ) == 0
    world_facts_before = (
        env.count("SELECT COUNT(*) FROM world_fact_records")
        if env.table_exists("world_fact_records")
        else 0
    )

    broadcast = env.client.post(
        "/news/broadcast",
        json={
            "variant_id": variant_id,
            "actor_id": BOB,
            "channel": "GLOBAL_MANDATORY",
            "visibility_level": "NORMAL",
        },
        headers=env.auth(BOB),
    )
    assert broadcast.status_code == 200, broadcast.text
    assert fake_text in env.feed_text()  # it is a public report
    # ...but never a formal signature or a world fact.
    if env.table_exists("news_issuances"):
        assert env.count(
            "SELECT COUNT(*) FROM news_issuances WHERE card_id = ?", (card_id,)
        ) == 0
        assert env.count(
            "SELECT COUNT(*) FROM news_issuances WHERE variant_id = ?", (variant_id,)
        ) == 0
    if env.table_exists("world_fact_records"):
        assert env.count("SELECT COUNT(*) FROM world_fact_records") == world_facts_before
    # A player cannot publish a *trusted* formal version merely by receiving it:
    # ALICE's trusted DISCLOSURE delivered privately to CAROL stays unpublishable
    # by CAROL.
    trusted_text = f"TRUSTED-FORMAL-{uuid4().hex[:8]}"
    _trusted_card, trusted_variant = env.seed_card(
        publisher="system",
        kind="DISCLOSURE",
        text=trusted_text,
        tags=("company_disclosure",),
        deliver_to=(CAROL,),
    )
    republish = env.client.post(
        "/news/broadcast",
        json={
            "variant_id": trusted_variant,
            "actor_id": CAROL,
            "channel": "GLOBAL_MANDATORY",
            "visibility_level": "NORMAL",
        },
        headers=env.auth(CAROL),
    )
    assert 400 <= republish.status_code < 500, republish.text
    assert trusted_text not in env.client.get("/news/public/feed", headers=env.base_headers).text
    assert trusted_text in env.client.get(f"/news/inbox/{CAROL}", headers=env.auth(CAROL)).text


# --- 6. Propagate: sender must be able to read; refused sends cost nothing; successful sends are billed once; private forwarding stays private ---


def test_propagate_requires_sender_read_and_bills_successful_deliveries(env):
    env.follow(follower=CAROL, followee=ALICE)
    secret = f"ALICE-PRIVATE-{uuid4().hex[:10]}"
    card_id, private_variant = env.seed_card(
        publisher=ALICE, text=secret, deliver_to=(ALICE,), grant_to=ALICE
    )

    # BOB cannot read the private version and cannot forward it by id.
    bob_cash = env.cash(BOB)
    deliveries_before = env.count("SELECT COUNT(*) FROM news_deliveries")
    refused = env.client.post(
        "/news/propagate",
        json={
            "variant_id": private_variant,
            "from_actor_id": BOB,
            "spend_cash": 100.0,
            "limit": 5,
        },
        headers=env.auth(BOB),
    )
    assert 400 <= refused.status_code < 500, refused.text
    assert secret not in refused.text
    assert env.cash(BOB) == pytest.approx(bob_cash)
    assert env.count("SELECT COUNT(*) FROM news_deliveries") == deliveries_before
    assert secret not in env.client.get(f"/news/inbox/{CAROL}", headers=env.auth(CAROL)).text

    # Spoofing ALICE as the sender is stopped before any charge.
    spoof = env.client.post(
        "/news/propagate",
        json={
            "variant_id": private_variant,
            "from_actor_id": ALICE,
            "spend_cash": 100.0,
            "limit": 5,
        },
        headers=env.auth(BOB),
    )
    assert spoof.status_code == 403, spoof.text
    assert env.cash(BOB) == pytest.approx(bob_cash)
    assert env.count("SELECT COUNT(*) FROM news_deliveries") == deliveries_before

    # ALICE reads her version: one follower -> one delivery, exactly one unit.
    alice_cash = env.cash(ALICE)
    key = f"prop-{uuid4()}"
    body = {
        "variant_id": private_variant,
        "from_actor_id": ALICE,
        "spend_cash": 10.0,
        "limit": 1,
        "request_id": key,
    }
    first = env.client.post("/news/propagate", json=body, headers=env.auth(ALICE))
    assert first.status_code == 200, first.text
    assert first.json()["delivered"] == 1
    assert env.cash(ALICE) == pytest.approx(alice_cash - 1.0)
    assert env.count("SELECT COUNT(*) FROM news_deliveries") == deliveries_before + 1
    assert secret in env.client.get(f"/news/inbox/{CAROL}", headers=env.auth(CAROL)).text

    # Replay with the same key: no second delivery and no second charge.
    replay = env.client.post("/news/propagate", json=body, headers=env.auth(ALICE))
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert env.cash(ALICE) == pytest.approx(alice_cash - 1.0)
    assert env.count("SELECT COUNT(*) FROM news_deliveries") == deliveries_before + 1

    # Paid private forwarding never enters the public feed.
    assert secret not in env.client.get("/news/public/feed", headers=env.base_headers).text


def test_private_recipient_may_forward_privately(env):
    env.follow(follower=CAROL, followee=BOB)
    secret = f"PRIVATE-TIP-{uuid4().hex[:10]}"
    card_id, private_variant = env.seed_card(
        publisher=ALICE, text=secret, deliver_to=(BOB,), grant_to=ALICE
    )
    bob_cash = env.cash(BOB)
    forwarded = env.client.post(
        "/news/propagate",
        json={"variant_id": private_variant, "from_actor_id": BOB, "limit": 5},
        headers=env.auth(BOB),
    )
    assert forwarded.status_code == 200, forwarded.text
    assert forwarded.json()["delivered"] == 1
    assert env.cash(BOB) == pytest.approx(bob_cash)  # social propagation is free
    assert secret in env.client.get(f"/news/inbox/{CAROL}", headers=env.auth(CAROL)).text
    # Still private: not in the public feed, not visible to MALLORY.
    assert secret not in env.client.get("/news/public/feed", headers=env.base_headers).text
    assert secret not in env.client.get(f"/news/inbox/{MALLORY}", headers=env.auth(MALLORY)).text
    assert env.event_count(BROADCAST_EVENTS) == 0


# --- 7. Legacy activate: owner only; client-supplied text is never content ---


def test_legacy_activation_ignores_client_text_and_requires_owner(env):
    card_id = f"card-{uuid4().hex}"
    with env.use_room():
        save_news(
            card_id=card_id,
            kind="RUMOR",
            publisher_id="system",
            text="SERVER-AUTHORED-CONTENT",
            symbols=["BLUEGOLD"],
            tags=[],
            truth_payload={"note": "activation"},
            published_at=datetime.now(timezone.utc).isoformat(),
        )
        NewsService(SqliteEventStore()).grant_ownership(
            card_id=card_id, to_user_id=ALICE, granter_id="system"
        )
    assert env.count("SELECT COUNT(*) FROM news_inventory_instances WHERE card_id = ?", (card_id,)) == 0

    # BOB does not own the card: cannot activate, no variant created.
    bob = env.client.post(
        f"/news/cards/{card_id}/activate",
        json={"actor_id": BOB, "text": "BOB-INJECTED"},
        headers=env.auth(BOB),
    )
    assert bob.status_code == 403, bob.text
    assert env.count(
        "SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (card_id,)
    ) == 0

    # ALICE owns the card.  The client text must be ignored; the variant text
    # is the server-authored card content and the author is the actor.
    ok = env.client.post(
        f"/news/cards/{card_id}/activate",
        json={"actor_id": ALICE, "text": "CLIENT-INJECTED-TEXT"},
        headers=env.auth(ALICE),
    )
    assert ok.status_code == 200, ok.text
    variant_id = ok.json()["variant_id"]
    rows = env.query("SELECT text, author_id FROM news WHERE variant_id = ?", (variant_id,))
    assert rows and rows[0]["text"] == "SERVER-AUTHORED-CONTENT"
    assert "CLIENT-INJECTED-TEXT" not in rows[0]["text"]
    assert rows[0]["author_id"] == ALICE

    # Activating again cannot inject another root or overwrite the text.
    again = env.client.post(
        f"/news/cards/{card_id}/activate",
        json={"actor_id": ALICE, "text": "SECOND-INJECTED"},
        headers=env.auth(ALICE),
    )
    assert again.status_code == 400, again.text
    assert env.count(
        "SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (card_id,)
    ) == 1


# --- 8. Operator routes (/news/tick, /news/chains/start, /news/suppress) are admin-only under strict auth; player tokens are refused with no effect ---


def test_operator_routes_require_admin_when_auth_is_on(env, monkeypatch):
    chain_body = {"kind": "MAJOR_EVENT", "actor_id": ALICE, "t0_seconds": 60, "omen_interval_seconds": 10, "abort_probability": 0.0, "grant_count": 1, "seed": 7}
    # chains/start: player token or a wrong admin token is refused with no chain row.
    denied_chain = env.client.post("/news/chains/start", json=chain_body, headers=env.auth(ALICE))
    assert denied_chain.status_code == 403, denied_chain.text
    assert env.count("SELECT COUNT(*) FROM news_chains") == 0
    wrong_admin = env.client.post("/news/chains/start", json=chain_body, headers={**env.auth(ALICE), "X-Admin-Token": "wrong"})
    assert wrong_admin.status_code == 403, wrong_admin.text
    assert env.count("SELECT COUNT(*) FROM news_chains") == 0
    # Admin token + matching player token (operator acting as a named actor).
    started = env.client.post("/news/chains/start", json=chain_body, headers=env.admin_as(ALICE))
    assert started.status_code == 200, started.text
    chain_id = started.json()["chain_id"]
    assert env.count("SELECT COUNT(*) FROM news_chains") == 1
    # Admin token alone is accepted; audit actor may be the trusted system identity.
    admin_chain = env.client.post("/news/chains/start", json={**chain_body, "actor_id": "system"}, headers=env.admin())
    assert admin_chain.status_code == 200, admin_chain.text
    assert env.count("SELECT COUNT(*) FROM news_chains") == 2

    # suppress: same admin-only boundary; refused calls add no budget/event.
    suppress_body = {"actor_id": ALICE, "chain_id": chain_id, "spend_influence": 2.0, "scope": "chain"}
    denied_suppress = env.client.post("/news/suppress", json=suppress_body, headers=env.auth(ALICE))
    assert denied_suppress.status_code == 403, denied_suppress.text
    assert env.query("SELECT suppression_budget_grants FROM news_chains WHERE chain_id = ?", (chain_id,))[0]["suppression_budget_grants"] == 0
    assert env.event_count(("news.propagation_suppressed", "EventType.NEWS_PROPAGATION_SUPPRESSED")) == 0
    ok_suppress = env.client.post("/news/suppress", json=suppress_body, headers=env.admin_as(ALICE))
    assert ok_suppress.status_code == 200, ok_suppress.text
    assert env.query("SELECT suppression_budget_grants FROM news_chains WHERE chain_id = ?", (chain_id,))[0]["suppression_budget_grants"] == 2
    assert env.event_count(("news.propagation_suppressed", "EventType.NEWS_PROPAGATION_SUPPRESSED")) == 1
    admin_suppress = env.client.post("/news/suppress", json={"actor_id": "system", "chain_id": chain_id, "spend_influence": 1.0, "scope": "chain"}, headers=env.admin())
    assert admin_suppress.status_code == 200, admin_suppress.text

    # tick: player token refused before the engine runs; admin token runs it.
    called: list[int] = []

    async def _fake_tick(*, now=None, limit=50):
        called.append(int(limit))
        return {"now": "2026-01-01T00:00:00+00:00", "chains": [], "spawned_events": []}

    monkeypatch.setattr(api._news_tick_engine, "tick", _fake_tick)
    denied_tick = env.client.post("/news/tick", json={"limit": 1}, headers=env.auth(ALICE))
    assert denied_tick.status_code == 403, denied_tick.text
    assert called == []
    ok_tick = env.client.post("/news/tick", json={"limit": 1}, headers=env.admin())
    assert ok_tick.status_code == 200, ok_tick.text
    assert called == [1]


# --- 9. Studio / global studio boundaries: player tokens never reach Studio ---


def test_studio_and_global_studio_require_admin(env):
    secret = f"STUDIO-SECRET-{uuid4().hex[:10]}"
    card_id, _ = env.seed_card(publisher=ALICE, text=secret, deliver_to=(ALICE,), grant_to=ALICE)

    # Player tokens cannot read the studio card/variant listings (which expose
    # the private original) even when claiming the privileged "author" role.
    studio_gets = (("/studio/news/cards", {"actor_id": "author"}), (f"/studio/news/cards/{card_id}/variants", {"actor_id": "author"}), (f"/global/studio/news/cards/{card_id}/variants", None))
    for path, params in studio_gets:
        resp = env.client.get(path, params=params, headers=env.auth(BOB))
        assert resp.status_code == 403, (path, resp.text)
        assert secret not in resp.text
    forged = env.client.post("/global/studio/news/variants/emit", json={"card_id": card_id, "author_id": "author", "text": "ADMIN-FORGED"}, headers=env.auth(BOB))
    assert forged.status_code == 403 and secret not in forged.text and "ADMIN-FORGED" not in forged.text

    # Debug routes that can forge events/orders also reject player tokens.
    debug = env.client.post("/debug/emit_event", json={"event_type": "news.broadcasted", "payload": {"variant_id": "x"}}, headers=env.auth(BOB))
    assert debug.status_code == 403

    # Direct card minting is GM/author-only: a player token (even claiming the
    # privileged actor id "author") cannot create cards.
    cards_before = env.count("SELECT COUNT(*) FROM news")
    for actor_id, headers in (("author", env.auth(BOB)), (BOB, env.auth(BOB))):
        mint = env.client.post("/news/cards", json={"actor_id": actor_id, "kind": "RUMOR", "truth_payload": {"note": "mint"}}, headers=headers)
        assert mint.status_code in {401, 403}, (actor_id, mint.text)
    assert env.count("SELECT COUNT(*) FROM news") == cards_before

    # The admin token still opens the Studio read path for the author role.
    ok = env.client.get("/studio/news/cards", params={"actor_id": "author"}, headers=env.admin())
    assert ok.status_code == 200, ok.text
    assert card_id in ok.text


# --- 10. Legacy store purchase: token-bound buyer, server quote only, replay safe ---


def test_legacy_store_purchase_is_token_bound_and_replay_safe(env):
    body = {"buyer_user_id": BOB, "kind": "RUMOR", "price_cash": 100_000.0, "symbols": ["BLUEGOLD"], "tags": ["legacy"]}
    # Spoofing another buyer is stopped by the token boundary.
    spoof = env.client.post("/news/store/purchase", json={**body, "buyer_user_id": ALICE}, headers=env.auth(BOB))
    assert spoof.status_code == 403, spoof.text
    assert env.cash(ALICE) == pytest.approx(100_000.0)
    assert env.count("SELECT COUNT(*) FROM news_ownership") == 0

    # A budget below the server quote is refused with no charge and no card.
    low = env.client.post("/news/store/purchase", json={**body, "price_cash": 1.0}, headers=env.auth(BOB))
    assert 400 <= low.status_code < 500, low.text
    assert env.cash(BOB) == pytest.approx(100_000.0)
    assert env.count("SELECT COUNT(*) FROM news") == 0
    assert env.count("SELECT COUNT(*) FROM news_ownership") == 0

    # A real purchase charges the server quote (1000) once; replay is free.
    key = f"buy-{uuid4()}"
    headers = {**env.auth(BOB), "Idempotency-Key": key}
    first = env.client.post("/news/store/purchase", json=body, headers=headers)
    assert first.status_code == 200, first.text
    assert env.cash(BOB) == pytest.approx(99_000.0)
    card_id = first.json()["card_id"]
    replay = env.client.post("/news/store/purchase", json=body, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json() == first.json()
    assert env.cash(BOB) == pytest.approx(99_000.0)
    assert env.count(
        "SELECT COUNT(*) FROM news_inventory_instances WHERE card_id = ?", (card_id,)
    ) == 1


# --- 11. Private derived text never leaks through any legacy failure path ---


def test_private_derived_text_never_leaks_through_legacy_routes(env):
    env.follow(follower=CAROL, followee=BOB)
    card_id, root_variant = env.seed_card(
        publisher=ALICE, text="BASE", deliver_to=(BOB,), grant_to=ALICE
    )
    # BOB (a reader of the root) rewrites it; the rewrite is private to BOB.
    mutated = env.client.post(
        "/news/variants/mutate",
        json={"parent_variant_id": root_variant, "editor_id": BOB, "new_text": "BASE-HIDDEN"},
        headers=env.auth(BOB),
    )
    assert mutated.status_code == 200, mutated.text
    derived = mutated.json()["new_variant_id"]
    secret = "BASE-HIDDEN"
    # BOB keeps the derived version privately (delivered only to himself).
    env.deliver(derived, to=BOB, from_actor=BOB)

    # Sanity: only BOB can read the derived version.
    assert secret in env.client.get(f"/news/inbox/{BOB}", headers=env.auth(BOB)).text
    for actor in (ALICE, CAROL, MALLORY):
        inbox = env.client.get(f"/news/inbox/{actor}", headers=env.auth(actor))
        assert inbox.status_code == 200 and secret not in inbox.text, actor

    feed_before = env.feed_text()
    deliveries_before = env.count("SELECT COUNT(*) FROM news_deliveries")
    variants_before = env.count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL")
    events_before = env.count("SELECT COUNT(*) FROM events")
    cash_before = {actor: env.cash(actor) for actor in (ALICE, CAROL, MALLORY)}

    def attempt(path, body, actor):
        return env.client.post(path, json=body, headers=env.auth(actor))

    attempts = [
        ("broadcast by root owner", attempt("/news/broadcast", {"variant_id": derived, "actor_id": ALICE, "channel": "GLOBAL_MANDATORY", "visibility_level": "NORMAL"}, ALICE)),
        ("propagate by unrelated player", attempt("/news/propagate", {"variant_id": derived, "from_actor_id": CAROL, "spend_cash": 5.0, "limit": 5}, CAROL)),
        ("mutate by root owner", attempt("/news/variants/mutate", {"parent_variant_id": derived, "editor_id": ALICE, "new_text": "ALICE-HIJACK"}, ALICE)),
        ("parent-linked emit by root owner", attempt("/news/variants/emit", {"card_id": card_id, "author_id": ALICE, "text": "ALICE-FREE", "parent_variant_id": derived}, ALICE)),
        ("legacy activate on an already-activated card", attempt(f"/news/cards/{card_id}/activate", {"actor_id": ALICE, "text": "ALICE-ACTIVATE"}, ALICE)),
        ("propagate quote by unrelated player", attempt("/news/propagate/quote", {"variant_id": derived, "from_actor_id": CAROL, "spend_cash": 10.0, "limit": 5}, CAROL)),
    ]
    for label, resp in attempts:
        assert 400 <= resp.status_code < 500, (label, resp.status_code, resp.text)
        assert secret not in resp.text, (label, resp.text)
        assert "ALICE-HIJACK" not in resp.text and "ALICE-FREE" not in resp.text

    # Nothing was created, delivered, broadcast, charged or evicted to feed.
    assert env.feed_text() == feed_before
    assert env.count("SELECT COUNT(*) FROM news_deliveries") == deliveries_before
    assert env.count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == variants_before
    assert env.count("SELECT COUNT(*) FROM events") == events_before
    for actor, before in cash_before.items():
        assert env.cash(actor) == pytest.approx(before), actor
    for actor in (ALICE, CAROL, MALLORY):
        assert secret not in env.client.get(f"/news/inbox/{actor}", headers=env.auth(actor)).text
    assert secret not in env.feed_text()
    # The derived text remains readable only by its author (BOB).
    assert secret in env.client.get(f"/news/inbox/{BOB}", headers=env.auth(BOB)).text


# --- 12. Trusted-system identity cannot be claimed through a player account alias ---


def test_player_named_gm_cannot_act_as_trusted_system(env):
    """A player account whose short id is ``gm`` must not inherit the trusted
    system bypass (which would open every private version and grant/broadcast
    right).  Either claiming the identity is refused, or it stays an ordinary
    player with no privileged access."""
    with env.use_room():
        create_account("user:gm", owner_type="user", initial_cash=100_000.0)
        news_db.create_user("gm")
    claim = env.client.post("/auth/claim", json={"actor_id": "gm"}, headers=env.base_headers)
    assert claim.status_code in {200, 403, 404}
    if claim.status_code in {403, 404}:
        return

    gm_headers = {**env.base_headers, "X-Player-Token": claim.json()["token"]}
    secret = f"PRIVATE-ROOT-{uuid4().hex[:10]}"
    card_id, private_variant = env.seed_card(
        publisher=ALICE, text=secret, deliver_to=(ALICE,), grant_to=ALICE
    )
    variants_before = env.count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL")
    deliveries_before = env.count("SELECT COUNT(*) FROM news_deliveries")
    grants_before = env.event_count(GRANTED_EVENTS)

    # Cannot read or rewrite ALICE's private root.
    mutate = env.client.post(
        "/news/variants/mutate",
        json={"parent_variant_id": private_variant, "editor_id": "gm", "new_text": secret + "!"},
        headers=gm_headers,
    )
    assert 400 <= mutate.status_code < 500, mutate.text
    assert secret not in mutate.text
    assert env.count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == variants_before

    # Cannot broadcast it, propagate it, or grant it.
    broadcast = env.client.post(
        "/news/broadcast",
        json={
            "variant_id": private_variant,
            "actor_id": "gm",
            "channel": "GLOBAL_MANDATORY",
            "visibility_level": "NORMAL",
        },
        headers=gm_headers,
    )
    assert 400 <= broadcast.status_code < 500, broadcast.text
    assert secret not in env.feed_text()

    propagate = env.client.post(
        "/news/propagate",
        json={"variant_id": private_variant, "from_actor_id": "gm", "spend_cash": 10.0, "limit": 5},
        headers=gm_headers,
    )
    assert 400 <= propagate.status_code < 500, propagate.text
    assert env.count("SELECT COUNT(*) FROM news_deliveries") == deliveries_before

    grant = env.client.post(
        "/news/ownership/grant",
        json={"card_id": card_id, "to_user_id": "gm", "granter_id": "gm"},
        headers=gm_headers,
    )
    assert 400 <= grant.status_code < 500, grant.text
    assert env.owner_rows(card_id) == [ALICE]
    assert env.event_count(GRANTED_EVENTS) == grants_before


def test_player_with_gm_colon_alias_cannot_act_as_trusted_system(env):
    """A bootstrapped account ``user:gm:audit`` may send its short alias
    ``gm:audit`` in a body; that alias must not be treated as a trusted system
    actor (``gm:*``) either."""
    with env.use_room():
        create_account("user:gm:audit", owner_type="user", initial_cash=100_000.0)
        news_db.create_user("user:gm:audit")
    claim = env.client.post(
        "/auth/claim", json={"actor_id": "user:gm:audit"}, headers=env.base_headers
    )
    assert claim.status_code in {200, 403, 404}
    if claim.status_code in {403, 404}:
        return

    alias_headers = {**env.base_headers, "X-Player-Token": claim.json()["token"]}
    secret = f"PRIVATE-ROOT-{uuid4().hex[:10]}"
    card_id, private_variant = env.seed_card(
        publisher=ALICE, text=secret, deliver_to=(ALICE,), grant_to=ALICE
    )
    feeds_before = env.feed_text()

    # The short alias matches the player token but is not a trusted issuer.
    mutate = env.client.post(
        "/news/variants/mutate",
        json={
            "parent_variant_id": private_variant,
            "editor_id": "gm:audit",
            "new_text": secret + "!",
        },
        headers=alias_headers,
    )
    assert 400 <= mutate.status_code < 500, mutate.text
    assert secret not in mutate.text

    broadcast = env.client.post(
        "/news/broadcast",
        json={
            "variant_id": private_variant,
            "actor_id": "gm:audit",
            "channel": "GLOBAL_MANDATORY",
            "visibility_level": "NORMAL",
        },
        headers=alias_headers,
    )
    assert 400 <= broadcast.status_code < 500, broadcast.text
    assert secret not in broadcast.text
    assert env.feed_text() == feeds_before


# --- 13. Public bootstrap must not mint reserved/system identities ---


@pytest.mark.parametrize(
    "player_id",
    [
        "gm",
        "user:gm",
        "gm:audit",
        "user:gm:audit",
        "system",
        "bot:miner",
    ],
)
def test_public_bootstrap_rejects_reserved_identities(env, player_id):
    """The unauthenticated onboarding route must not create accounts whose
    identity aliases a reserved system/service actor (which would otherwise
    give them the trusted-system bypass until auth hardening catches it)."""
    expected_account = f"user:{player_id.lower()}"
    resp = env.client.post(
        "/players/bootstrap",
        json={"player_id": player_id},
        headers=env.base_headers,
    )
    assert resp.status_code in {400, 403}, (player_id, resp.status_code, resp.text)
    assert env.count(
        "SELECT COUNT(*) FROM accounts WHERE account_id = ?", (expected_account,)
    ) == 0
    assert env.count(
        "SELECT COUNT(*) FROM news_users WHERE user_id = ? OR user_id = ?",
        (player_id, expected_account),
    ) == 0


def test_public_bootstrap_still_creates_an_ordinary_player(env):
    resp = env.client.post(
        "/players/bootstrap",
        json={"player_id": "newbie"},
        headers=env.base_headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["caste_id"] in {"ELITE", "MIDDLE", "WORKING"}
    assert env.count("SELECT COUNT(*) FROM accounts WHERE account_id = ?", ("user:newbie",)) == 1
    claim = env.client.post(
        "/auth/claim", json={"actor_id": "newbie"}, headers=env.base_headers
    )
    assert claim.status_code == 200, claim.text
