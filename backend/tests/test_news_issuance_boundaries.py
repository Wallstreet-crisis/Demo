"""P0 issuance boundaries for player-facing parent-less news emission.

Rules verified through real HTTP + token auth on an isolated room DB:

* a publisher/owner may issue the **first** root of an empty card for free;
* once the card has a root, a non-trusted publisher/owner must not mint
  another free parent-less root: a clear business error points to the billed
  parent-linked rewrite or a new independent card;
* parent-linked emit/mutate remain billed rewrites; unrelated actors still get
  the generic "card not accessible";
* market purchase/activation first-root paths, legacy activation, trusted
  system formal corrections/new roots, scheduled/prewritten runtime roots and
  a fresh independent card all remain valid;
* a player-issued root never inherits formal issuance, ownership or guidance.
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
from ifrontier.app.ws import hub
from ifrontier.infra.sqlite import db, news as news_db, schema
from ifrontier.infra.sqlite.db import close_connection, get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.infra.sqlite.news import save_news
from ifrontier.infra.sqlite import news_issuance as issuance_db
from ifrontier.services import system_guidance as guidance_service
from ifrontier.services.news import NewsService
from ifrontier.services.news_market import NewsMarketService
from ifrontier.services.news_mutation import emit_variant_authorized

ALICE = "user:alice"
BOB = "user:bob"
CAROL = "user:carol"
DAVE = "user:dave"
ADMIN_TOKEN = "issuance-boundary-admin-token"

VARIANT_EVENTS = ("news.variant_emitted", "EventType.NEWS_VARIANT_EMITTED")
BROADCAST_EVENTS = ("news.broadcasted", "EventType.NEWS_BROADCASTED")


@pytest.fixture
def env(tmp_path, monkeypatch):
    room = f"issuance-guard-{uuid4().hex[:10]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    monkeypatch.setattr(api._commonbot_emergency_runner, "maybe_react", lambda **kw: [])
    monkeypatch.setattr(api._commonbot_emergency_runner, "react_to_delivery", lambda **kw: [])
    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(tmp_path / "global_studio.db"))
    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"issuance-guard-secret-{uuid4().hex}")
    monkeypatch.setenv("IF_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.delenv("IF_AUTH_TTL_SECONDS", raising=False)
    monkeypatch.delenv("IF_NEWS_ALLOW_DIRECT_CREATE", raising=False)
    monkeypatch.delenv("IF_NEWS_MARKET_DISCLOSE_REQUIRES_RIGHT", raising=False)
    # Deterministic linear billing (p=1, r=1) so a one-unit rewrite costs 1.0.
    monkeypatch.setenv("IF_NEWS_MUTATION_FIRST_CHAR_CASH", "1.0")
    monkeypatch.setenv("IF_NEWS_MUTATION_GROWTH_RATIO", "1.0")
    monkeypatch.delenv("IF_NEWS_MUTATE_CASH_PER_CHAR", raising=False)

    token = db.room_id_var.set(room)
    schema.init_schema()
    for actor, cash in (
        (ALICE, 100_000.0),
        (BOB, 100_000.0),
        (CAROL, 100_000.0),
        (DAVE, 100_000.0),
    ):
        create_account(actor, owner_type="user", initial_cash=cash)
        news_db.create_user(actor)

    client = TestClient(app)
    base_headers = {"X-Room-Id": room}
    tokens: dict[str, str] = {}

    def auth(actor: str) -> dict[str, str]:
        if actor not in tokens:
            resp = client.post("/auth/claim", json={"actor_id": actor}, headers=base_headers)
            assert resp.status_code == 200, resp.text
            tokens[actor] = resp.json()["token"]
        return {**base_headers, "X-Player-Token": tokens[actor]}

    def post(path: str, body: dict, *, actor: str, key: str | None = None):
        headers = auth(actor)
        if key is not None:
            headers = {**headers, "Idempotency-Key": key}
        return client.post(path, json=body, headers=headers)

    def count(sql: str, params: tuple = ()) -> int:
        row = get_connection().execute(sql, params).fetchone()
        return int(row[0]) if row is not None else 0

    def event_count(types: tuple[str, ...]) -> int:
        marks = ",".join("?" for _ in types)
        return count(f"SELECT COUNT(*) FROM events WHERE event_type IN ({marks})", types)

    def cash(actor: str) -> float:
        return float(get_snapshot(actor).cash)

    def feed_text() -> str:
        resp = client.get("/news/public/feed", headers=base_headers)
        assert resp.status_code == 200, resp.text
        return resp.text

    def service() -> NewsService:
        return NewsService(SqliteEventStore())

    def empty_card(
        publisher: str = ALICE,
        *,
        kind: str = "RUMOR",
        tags: tuple[str, ...] = (),
        grant_to: tuple[str, ...] = (),
        scheduled_at: str | None = None,
        parent_card_id: str | None = None,
    ) -> str:
        svc = service()
        card_id, _ = svc.create_card(
            kind=kind,
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"note": "issuance boundary"},
            symbols=["BLUEGOLD"],
            tags=list(tags),
            actor_id=publisher,
            scheduled_at=scheduled_at,
            parent_card_id=parent_card_id,
        )
        for owner in grant_to:
            svc.grant_ownership(card_id=card_id, to_user_id=owner, granter_id="system")
        return card_id

    def seed_card(
        *,
        publisher: str = ALICE,
        text: str = "root text",
        kind: str = "RUMOR",
        tags: tuple[str, ...] = (),
        grant_to: str | None = None,
    ) -> tuple[str, str]:
        svc = service()
        card_id, _ = svc.create_card(
            kind=kind,
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"note": "issuance boundary"},
            symbols=["BLUEGOLD"],
            tags=list(tags),
            actor_id=publisher,
        )
        variant_id, _ = svc.emit_variant(card_id=card_id, author_id=publisher, text=text)
        if grant_to is not None:
            svc.grant_ownership(card_id=card_id, to_user_id=grant_to, granter_id="system")
        return card_id, variant_id

    def create_offer(**overrides) -> dict:
        defaults = {
            "buyer_user_id": ALICE,
            "kind": "RUMOR",
            "source": "test",
            "delivery_mode": "IMMEDIATE",
            "price_cash": 800.0,
            "text_template": "Server authored content for {symbol}.",
            "description": "server content",
            "symbols": [],
            "tags": ["test"],
            "rights": {},
            "stock_total": 1,
        }
        defaults.update(overrides)
        return NewsMarketService(service(), event_store=SqliteEventStore()).create_offer(**defaults)

    def purchase(offer_id: str, *, actor: str = ALICE) -> dict:
        resp = post(
            "/news/market/purchase",
            {"offer_id": offer_id},
            actor=actor,
            key=f"buy-{uuid4()}",
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    @contextmanager
    def use_room():
        here = db.room_id_var.set(room)
        try:
            yield
        finally:
            db.room_id_var.reset(here)

    try:
        yield SimpleNamespace(
            room=room,
            tmp_path=tmp_path,
            client=client,
            base_headers=base_headers,
            auth=auth,
            post=post,
            count=count,
            event_count=event_count,
            cash=cash,
            feed_text=feed_text,
            service=service,
            empty_card=empty_card,
            seed_card=seed_card,
            create_offer=create_offer,
            purchase=purchase,
            use_room=use_room,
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


def test_first_root_free_second_root_refused_and_billed_rewrite_remains(env):
    card_id = env.empty_card(ALICE, grant_to=(ALICE,))

    first = env.post(
        "/news/variants/emit",
        {"card_id": card_id, "author_id": ALICE, "text": "first root"},
        actor=ALICE,
    )
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["billed"] is False and first_body["depth"] == 0
    root_id = first_body["variant_id"]

    variants_before = env.count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL")
    events_before = env.event_count(VARIANT_EVENTS)
    cash_before = env.cash(ALICE)
    owners_before = env.count("SELECT COUNT(*) FROM news_ownership WHERE card_id = ?", (card_id,))

    # A second parent-less root on the same card is a free re-issue: refused on
    # both the legacy and the new mutation router with an explainable error.
    for path, key in (
        ("/news/variants/emit", f"deny-legacy-{uuid4()}"),
        ("/news/mutations/emit", f"deny-new-{uuid4()}"),
    ):
        denied = env.post(
            path,
            {"card_id": card_id, "author_id": ALICE, "text": "SECOND-FREE-ROOT"},
            actor=ALICE,
            key=key,
        )
        assert denied.status_code == 409, (path, denied.text)
        assert "already has a published version" in denied.json()["detail"]
        assert "SECOND-FREE-ROOT" not in denied.text

    assert env.count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == variants_before
    assert env.event_count(VARIANT_EVENTS) == events_before
    assert env.cash(ALICE) == pytest.approx(cash_before)
    assert env.count("SELECT COUNT(*) FROM news_ownership WHERE card_id = ?", (card_id,)) == owners_before
    assert news_db.get_variant(root_id)["text"] == "first root"

    # An unrelated player gets the generic response, not a card-state oracle.
    unrelated = env.post(
        "/news/variants/emit",
        {"card_id": card_id, "author_id": CAROL, "text": "CAROL-TAKEOVER"},
        actor=CAROL,
    )
    assert unrelated.status_code == 404, unrelated.text
    assert unrelated.json()["detail"] == "card not accessible"
    assert "CAROL-TAKEOVER" not in unrelated.text
    assert env.count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == variants_before

    # Parent-linked emit still works and is billed (not the free root path).
    rewritten = env.post(
        "/news/variants/emit",
        {
            "card_id": card_id,
            "author_id": ALICE,
            "text": "first root!",
            "parent_variant_id": root_id,
        },
        actor=ALICE,
        key=f"rewrite-{uuid4()}",
    )
    assert rewritten.status_code == 200, rewritten.text
    rewritten_body = rewritten.json()
    assert rewritten_body["billed"] is True and rewritten_body["depth"] == 1
    assert rewritten_body["edit_units"] == 1 and rewritten_body["cost_cash"] == 1.0
    assert env.cash(ALICE) == pytest.approx(cash_before - 1.0)
    assert env.count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == variants_before + 1

    # A new independent card may still be opened with a free first root.
    fresh_card_id = env.empty_card(ALICE)
    fresh = env.post(
        "/news/variants/emit",
        {"card_id": fresh_card_id, "author_id": ALICE, "text": "independent submission"},
        actor=ALICE,
    )
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["billed"] is False and fresh.json()["depth"] == 0


def test_owner_without_publisher_rights_gets_only_the_first_root(env):
    # Publisher is the trusted system; ALICE is only the current owner.
    card_id = env.empty_card("system", grant_to=(ALICE,))

    first = env.post(
        "/news/variants/emit",
        {"card_id": card_id, "author_id": ALICE, "text": "owner first root"},
        actor=ALICE,
    )
    assert first.status_code == 200, first.text
    root_id = first.json()["variant_id"]

    second = env.post(
        "/news/variants/emit",
        {"card_id": card_id, "author_id": ALICE, "text": "owner second root"},
        actor=ALICE,
    )
    assert second.status_code == 409, second.text
    assert "already has a published version" in second.json()["detail"]
    assert env.count("SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (card_id,)) == 1

    # A co-owner added before the first root is also only entitled to that root.
    co_card = env.empty_card("system", grant_to=(ALICE,))
    svc = env.service()
    svc.grant_ownership(card_id=co_card, to_user_id=DAVE, granter_id="system")
    first_co = env.post(
        "/news/variants/emit",
        {"card_id": co_card, "author_id": DAVE, "text": "co-owner first root"},
        actor=DAVE,
    )
    assert first_co.status_code == 200, first_co.text
    second_co = env.post(
        "/news/variants/emit",
        {"card_id": co_card, "author_id": DAVE, "text": "co-owner second root"},
        actor=DAVE,
    )
    assert second_co.status_code == 409, second_co.text
    assert news_db.get_variant(root_id)["text"] == "owner first root"


def test_market_purchase_and_activation_first_roots_remain(env):
    # IMMEDIATE purchase creates the card and its first root in one server path.
    immediate_offer = env.create_offer(
        kind="RUMOR",
        delivery_mode="IMMEDIATE",
        text_template="immediate market text",
        description="immediate market text",
    )
    bought = env.purchase(immediate_offer["offer_id"])
    card_id = bought["card_id"]
    variant_id = bought["variant_id"]
    assert card_id and variant_id
    assert news_db.get_variant(variant_id)["text"] == "immediate market text"

    denied = env.post(
        "/news/variants/emit",
        {"card_id": card_id, "author_id": ALICE, "text": "buyer free second root"},
        actor=ALICE,
    )
    assert denied.status_code == 409, denied.text
    assert "already has a published version" in denied.json()["detail"]
    assert env.count("SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (card_id,)) == 1

    # The buyer may still write a billed child rewrite.
    rewrite = env.post(
        "/news/variants/emit",
        {
            "card_id": card_id,
            "author_id": ALICE,
            "text": "immediate market text!",
            "parent_variant_id": variant_id,
        },
        actor=ALICE,
        key=f"mk-rw-{uuid4()}",
    )
    assert rewrite.status_code == 200, rewrite.text
    assert rewrite.json()["billed"] is True and rewrite.json()["depth"] == 1

    # MANUAL holding: the first root belongs to inventory activation, not a
    # player parent-less emit on the held card.
    manual_offer = env.create_offer(
        kind="RUMOR",
        delivery_mode="MANUAL",
        text_template="manual server text",
        description="manual server text",
        price_cash=700.0,
    )
    manual = env.purchase(manual_offer["offer_id"])
    manual_card = manual["card_id"]
    instance_id = manual["instance_id"]
    assert manual["variant_id"] is None and manual["status"] == "HELD"
    assert env.count("SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (manual_card,)) == 0

    preempt = env.post(
        "/news/variants/emit",
        {"card_id": manual_card, "author_id": ALICE, "text": "buyer pre-empt root"},
        actor=ALICE,
    )
    assert preempt.status_code == 409, preempt.text
    assert "market holding" in preempt.json()["detail"]
    assert env.count("SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (manual_card,)) == 0
    assert env.count("SELECT COUNT(*) FROM news_deliveries WHERE card_id = ?", (manual_card,)) == 0

    # Real legacy activation route on a market card goes through activation.
    activated = env.post(
        f"/news/cards/{manual_card}/activate",
        {"actor_id": ALICE, "text": "CLIENT-INJECTED"},
        actor=ALICE,
    )
    assert activated.status_code == 200, activated.text
    activated_variant = activated.json()["variant_id"]
    assert news_db.get_variant(activated_variant)["text"] == "manual server text"
    assert env.count("SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (manual_card,)) == 1

    # After activation the card has a root: a second free root is refused.
    after = env.post(
        "/news/variants/emit",
        {"card_id": manual_card, "author_id": ALICE, "text": "second root after activation"},
        actor=ALICE,
    )
    assert after.status_code == 409, after.text
    assert "already has a published version" in after.json()["detail"]
    assert env.count("SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (manual_card,)) == 1


def test_legacy_activate_and_trusted_system_corrections_remain(env):
    # Legacy non-market activation (owner, no inventory holding) issues the
    # first server-authored root once; client text is ignored.
    legacy_card = f"legacy-card-{uuid4().hex[:10]}"
    with env.use_room():
        save_news(
            card_id=legacy_card,
            kind="RUMOR",
            publisher_id="system",
            text="SERVER-AUTHORED-CONTENT",
            symbols=["BLUEGOLD"],
            tags=[],
            truth_payload={"note": "activation"},
            published_at=datetime.now(timezone.utc).isoformat(),
        )
        env.service().grant_ownership(card_id=legacy_card, to_user_id=ALICE, granter_id="system")

    act = env.post(
        f"/news/cards/{legacy_card}/activate",
        {"actor_id": ALICE, "text": "CLIENT-INJECTED-TEXT"},
        actor=ALICE,
    )
    assert act.status_code == 200, act.text
    legacy_variant = act.json()["variant_id"]
    row = news_db.get_variant(legacy_variant)
    assert row["text"] == "SERVER-AUTHORED-CONTENT" and row["author_id"] == ALICE
    again = env.post(
        f"/news/cards/{legacy_card}/activate",
        {"actor_id": ALICE, "text": "SECOND-INJECTED"},
        actor=ALICE,
    )
    assert again.status_code == 400, again.text
    assert env.count(
        "SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (legacy_card,)
    ) == 1

    # Trusted formal card: player publisher/owner cannot mint a new free root.
    svc = env.service()
    formal_card, _ = svc.create_card(
        kind="DISCLOSURE",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={"note": "formal"},
        symbols=["BLUEGOLD"],
        tags=["company_disclosure"],
        actor_id="system",
    )
    official_root, _ = svc.emit_variant(
        card_id=formal_card, author_id="system", text="Official notice: bridge open."
    )
    assert issuance_db.get_issuance(official_root) is not None
    svc.grant_ownership(card_id=formal_card, to_user_id=ALICE, granter_id="system")
    issuances_before = env.count("SELECT COUNT(*) FROM news_issuances WHERE card_id = ?", (formal_card,))
    events_before = env.event_count(VARIANT_EVENTS)

    player_attempt = env.post(
        "/news/variants/emit",
        {"card_id": formal_card, "author_id": ALICE, "text": "Official notice: player copy."},
        actor=ALICE,
    )
    assert player_attempt.status_code == 409, player_attempt.text
    assert "already has a published version" in player_attempt.json()["detail"]
    assert env.count("SELECT COUNT(*) FROM news_issuances WHERE card_id = ?", (formal_card,)) == issuances_before
    assert env.event_count(VARIANT_EVENTS) == events_before

    # Trusted system formal correction via a new parent-less root still works:
    # new version gets its own issuance, existing ownership is not moved.
    trusted = emit_variant_authorized(
        svc,
        card_id=formal_card,
        author_id="system",
        text="Official correction: bridge open; closure notice withdrawn.",
    )
    assert trusted["billed"] is False and trusted["parent_variant_id"] is None
    new_root = trusted["variant_id"]
    assert new_root != official_root
    new_issuance = issuance_db.get_issuance(new_root)
    assert new_issuance is not None and new_issuance["variant_id"] == new_root
    assert news_db.get_card_owner(formal_card) == ALICE
    assert guidance_service.list_guidance_issuances(variant_id=new_root) == []

    # Parent-linked trusted correction with explicit issuance metadata remains.
    correction, _ = svc.emit_variant(
        card_id=formal_card,
        author_id="system",
        text="Official correction 2: previous closure notice withdrawn.",
        parent_variant_id=official_root,
        issuance={
            "issuer_kind": "SYSTEM",
            "source_type": "formal_correction",
            "source_ref": f"correction:{formal_card}",
            "issued_at": datetime.now(timezone.utc).isoformat(),
            "corrects_variant_id": official_root,
            "supersedes_variant_id": official_root,
            "scope": {"card_kind": "DISCLOSURE"},
        },
    )
    correction_view = issuance_db.get_issuance(correction)
    assert correction_view is not None
    assert correction_view["source_type"] == "formal_correction"
    assert correction_view["corrects_variant_id"] == official_root

    # Trusted system root on a non-formal player card: no rare seal, no
    # ownership takeover, no inherited guidance.
    player_card, player_root = env.seed_card(publisher=ALICE, text="player root", grant_to=ALICE)
    trusted_player = emit_variant_authorized(
        svc, card_id=player_card, author_id="system", text="trusted system annotation"
    )
    assert trusted_player["variant_id"] != player_root
    assert issuance_db.get_issuance(trusted_player["variant_id"]) is None
    assert news_db.get_card_owner(player_card) == ALICE
    assert guidance_service.list_guidance_issuances(variant_id=trusted_player["variant_id"]) == []


def test_scheduled_prewritten_cards_publish_through_the_tick(env):
    # A system-scheduled card (template/prewritten or a chain child) already
    # exists before its runtime root; the player publisher must not pre-empt it.
    parent_card_id = env.empty_card("system")
    scheduled = f"{datetime.now(timezone.utc).isoformat()}"
    child_card_id = env.empty_card(
        ALICE,
        scheduled_at=scheduled,
        parent_card_id=parent_card_id,
    )

    preempt = env.post(
        "/news/variants/emit",
        {"card_id": child_card_id, "author_id": ALICE, "text": "BUYER-PREEMPT-ROOT"},
        actor=ALICE,
    )
    assert preempt.status_code == 409, preempt.text
    assert "system-scheduled" in preempt.json()["detail"]
    assert env.count(
        "SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (child_card_id,)
    ) == 0
    assert env.event_count(VARIANT_EVENTS) == 0

    # Trusted runtime machinery emits the first root directly (the tick path).
    svc = env.service()
    runtime = emit_variant_authorized(
        svc, card_id=child_card_id, author_id="system", text="runtime tick root"
    )
    assert runtime["variant_id"] and runtime["billed"] is False
    assert news_db.get_variant(runtime["variant_id"])["text"] == "runtime tick root"
    assert env.count(
        "SELECT COUNT(*) FROM news WHERE card_id = ? AND variant_id IS NOT NULL", (child_card_id,)
    ) == 1


def test_player_root_never_inherits_formal_seal_ownership_or_guidance(env):
    card_id = env.empty_card(
        ALICE, kind="DISCLOSURE", tags=("company_disclosure", "world_fact:fake")
    )
    facts_before = env.count("SELECT COUNT(*) FROM world_fact_records") if env.count(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='world_fact_records'"
    ) else 0

    emitted = env.post(
        "/news/variants/emit",
        {"card_id": card_id, "author_id": ALICE, "text": "FAKE-FORMAL-ROOT"},
        actor=ALICE,
    )
    assert emitted.status_code == 200, emitted.text
    variant_id = emitted.json()["variant_id"]

    assert issuance_db.get_issuance(variant_id) is None
    assert env.count("SELECT COUNT(*) FROM news_issuances WHERE card_id = ?", (card_id,)) == 0
    assert news_db.get_card_owner(card_id) is None
    assert guidance_service.list_guidance_issuances(variant_id=variant_id) == []
    if env.count("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='world_fact_records'"):
        assert env.count("SELECT COUNT(*) FROM world_fact_records") == facts_before

    # The ordinary player root is still a public report, not a formal seal.
    broadcast = env.post(
        "/news/broadcast",
        {
            "variant_id": variant_id,
            "actor_id": ALICE,
            "channel": "GLOBAL_MANDATORY",
            "visibility_level": "NORMAL",
        },
        actor=ALICE,
        key=f"fake-bc-{uuid4()}",
    )
    assert broadcast.status_code == 200, broadcast.text
    assert "FAKE-FORMAL-ROOT" in env.feed_text()
    assert issuance_db.get_issuance(variant_id) is None
