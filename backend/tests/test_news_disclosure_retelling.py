"""P0 retelling vs. original-disclosure rights for market/inventory items.

Product rule under test (config ``IF_NEWS_MARKET_DISCLOSE_REQUIRES_RIGHT``,
default strict ``1``; ``0`` is the explicit legacy control):

* a buyer becoming the author of a delivered ``disclose:false`` original must
  not silently broadcast that original (or a same-source rewrite on that card);
* personal retelling stays allowed through a fresh independent card;
* a holder with an effective ``disclose:true`` right may publish the original
  and its same-source rewrites; after resale the former owner is denied and
  the current holder is allowed;
* once the root is already public, a private child follows the ordinary
  author/owner rule (an author may publish their own rewrite; an unrelated
  private recipient still may not leak it);
* evidence PUBLIC disclosure follows the same rule, while limited-scope
  READERS disclosure remains available as private proof and purchase/inventory
  receipts stay holder-only (honest third-party verification boundary).
"""

from __future__ import annotations

import hashlib
import sys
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
from ifrontier.services.news import NewsService
from ifrontier.services.news_access import (
    MARKET_DISCLOSE_REQUIRES_RIGHT_ENV,
    market_disclose_requires_right,
)
from ifrontier.services.news_evidence import NewsEvidenceService
from ifrontier.services.news_market import NewsMarketService

ALICE = "user:alice"
BOB = "user:bob"
CAROL = "user:carol"
DAVE = "user:dave"
ADMIN_TOKEN = "disclosure-guard-admin-token"

BROADCAST_EVENTS = ("news.broadcasted", "EventType.NEWS_BROADCASTED")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


@pytest.fixture
def env(tmp_path, monkeypatch):
    room = f"disclosure-guard-{uuid4().hex[:10]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    monkeypatch.setattr(api._commonbot_emergency_runner, "maybe_react", lambda **kw: [])
    monkeypatch.setattr(api._commonbot_emergency_runner, "react_to_delivery", lambda **kw: [])
    monkeypatch.setenv("IF_ROOM_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("IF_GLOBAL_STUDIO_DB", str(tmp_path / "global_studio.db"))
    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"disclosure-guard-secret-{uuid4().hex}")
    monkeypatch.setenv("IF_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.delenv("IF_AUTH_TTL_SECONDS", raising=False)
    monkeypatch.delenv("IF_NEWS_ALLOW_DIRECT_CREATE", raising=False)
    # The product rule defaults to strict; individual tests may toggle it.
    monkeypatch.delenv(MARKET_DISCLOSE_REQUIRES_RIGHT_ENV, raising=False)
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

    def feed_text() -> str:
        resp = client.get("/news/public/feed", headers=base_headers)
        assert resp.status_code == 200, resp.text
        return resp.text

    def service() -> NewsService:
        return NewsService(SqliteEventStore())

    def empty_card(publisher: str = ALICE) -> str:
        svc = service()
        card_id, _ = svc.create_card(
            kind="RUMOR",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"note": "retelling"},
            symbols=["BLUEGOLD"],
            tags=[],
            actor_id=publisher,
        )
        return card_id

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

    def broadcast(variant_id: str, actor: str):
        return post(
            "/news/broadcast",
            {
                "variant_id": variant_id,
                "actor_id": actor,
                "channel": "GLOBAL_MANDATORY",
                "visibility_level": "NORMAL",
            },
            actor=actor,
            key=f"bc-{uuid4()}",
        )

    def deliver(variant_id: str, *, to: str, frm: str = ALICE) -> None:
        service().deliver_variant(
            variant_id=variant_id,
            to_player_id=to,
            from_actor_id=frm,
            visibility_level="NORMAL",
            delivery_reason="DIRECT",
        )

    try:
        yield SimpleNamespace(
            room=room,
            client=client,
            base_headers=base_headers,
            auth=auth,
            post=post,
            count=count,
            event_count=event_count,
            feed_text=feed_text,
            service=service,
            empty_card=empty_card,
            create_offer=create_offer,
            purchase=purchase,
            broadcast=broadcast,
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


def test_disclose_false_original_denied_retelling_routes_allowed(env):
    offer = env.create_offer(
        text_template="Protected original text", description="Protected original text"
    )
    bought = env.purchase(offer["offer_id"])
    card_id = bought["card_id"]
    root_id = bought["variant_id"]
    instance_id = bought["instance_id"]
    assert news_db.get_variant(root_id)["author_id"] == ALICE
    assert news_db.get_card_owner(card_id) == ALICE

    feed_before = env.feed_text()
    broadcasts_before = env.event_count(BROADCAST_EVENTS)
    deliveries_before = env.count("SELECT COUNT(*) FROM news_deliveries")

    # The buyer is also the author/owner of the delivered original, but the
    # holding forbids disclosure: public broadcast is denied with no side effect.
    denied = env.broadcast(root_id, ALICE)
    assert denied.status_code == 403, denied.text
    assert "not allowed to publicly disclose" in denied.json()["detail"]
    assert "Protected original text" not in denied.text
    assert env.feed_text() == feed_before
    assert env.event_count(BROADCAST_EVENTS) == broadcasts_before
    assert env.count("SELECT COUNT(*) FROM news_deliveries") == deliveries_before

    # Service-level predicate enforces the same rule (defense in depth).
    with pytest.raises(ValueError):
        env.service().broadcast_variant(
            variant_id=root_id,
            channel="GLOBAL_MANDATORY",
            visibility_level="NORMAL",
            actor_id=ALICE,
        )
    assert env.event_count(BROADCAST_EVENTS) == broadcasts_before

    # The inventory's own disclosure boundary also refuses (no disclose right).
    disclose_denied = env.post(
        f"/news/inventory/{instance_id}/disclose",
        {"scope": "PUBLIC"},
        actor=ALICE,
        key=f"disc-{uuid4()}",
    )
    assert disclose_denied.status_code == 403, disclose_denied.text
    assert "DISCLOSE_NOT_ALLOWED" in disclose_denied.json()["detail"]

    # Same-source rewrite by the current holder: a paid child version, still
    # protected while the root is private.
    child = env.post(
        "/news/variants/emit",
        {
            "card_id": card_id,
            "author_id": ALICE,
            "text": "Protected original text revised",
            "parent_variant_id": root_id,
        },
        actor=ALICE,
        key=f"child-{uuid4()}",
    )
    assert child.status_code == 200, child.text
    assert child.json()["billed"] is True and child.json()["depth"] == 1
    child_id = child.json()["variant_id"]
    child_denied = env.broadcast(child_id, ALICE)
    assert child_denied.status_code == 403, child_denied.text
    assert env.feed_text() == feed_before
    assert env.event_count(BROADCAST_EVENTS) == broadcasts_before

    # Same-source rewrite by a non-holder author (BOB got a private copy):
    # also denied while the root source is private.
    env.deliver(root_id, to=BOB, frm=ALICE)
    bob_child = env.post(
        "/news/variants/emit",
        {
            "card_id": card_id,
            "author_id": BOB,
            "text": "Bob same-source rewrite",
            "parent_variant_id": root_id,
        },
        actor=BOB,
        key=f"bob-child-{uuid4()}",
    )
    assert bob_child.status_code == 200, bob_child.text
    bob_denied = env.broadcast(bob_child.json()["variant_id"], BOB)
    assert bob_denied.status_code == 403, bob_denied.text
    assert env.feed_text() == feed_before
    assert env.event_count(BROADCAST_EVENTS) == broadcasts_before

    # Personal retelling through a fresh independent card is still allowed and
    # does not inherit the original's holding, formal seal or ownership.
    retell_card = env.empty_card(ALICE)
    retell = env.post(
        "/news/variants/emit",
        {
            "card_id": retell_card,
            "author_id": ALICE,
            "text": "In my own words: a source claims the protected statement.",
        },
        actor=ALICE,
    )
    assert retell.status_code == 200, retell.text
    retell_id = retell.json()["variant_id"]
    retell_ok = env.broadcast(retell_id, ALICE)
    assert retell_ok.status_code == 200, retell_ok.text
    feed_after = env.feed_text()
    assert "In my own words" in feed_after
    assert "Protected original text" not in feed_after
    assert env.count(
        "SELECT COUNT(*) FROM news_issuances WHERE variant_id = ?", (retell_id,)
    ) == 0
    assert news_db.get_card_owner(retell_card) is None


def test_disclose_true_holder_right_and_resale_boundary(env):
    # Holder with effective disclose:true may publish the original.
    offer = env.create_offer(
        text_template="Disclosable original", rights={"disclose": True}
    )
    bought = env.purchase(offer["offer_id"])
    ok = env.broadcast(bought["variant_id"], ALICE)
    assert ok.status_code == 200, ok.text
    assert "Disclosable original" in env.feed_text()

    # Resale before any public broadcast: the former owner (also the original
    # author) is denied, while the current holder with disclose:true is allowed.
    resale_offer = env.create_offer(
        text_template="Resale original", rights={"disclose": True, "resale": True}
    )
    resale = env.purchase(resale_offer["offer_id"])
    transfer = env.post(
        f"/news/inventory/{resale['instance_id']}/transfer",
        {"to_user_id": BOB, "price_cash": 0.0},
        actor=ALICE,
        key=f"xfer-{uuid4()}",
    )
    assert transfer.status_code == 200, transfer.text
    assert news_db.get_card_owner(resale["card_id"]) == BOB

    former = env.broadcast(resale["variant_id"], ALICE)
    assert former.status_code == 403, former.text
    assert "Resale original" not in env.feed_text()

    current = env.broadcast(resale["variant_id"], BOB)
    assert current.status_code == 200, current.text
    assert "Resale original" in env.feed_text()

    # A holder with disclose:true may publish its own same-source rewrite too.
    rewrite_offer = env.create_offer(
        text_template="Holder rewrite original", rights={"disclose": True}
    )
    rewrite = env.purchase(rewrite_offer["offer_id"])
    child = env.post(
        "/news/variants/emit",
        {
            "card_id": rewrite["card_id"],
            "author_id": ALICE,
            "text": "Holder rewrite original plus note",
            "parent_variant_id": rewrite["variant_id"],
        },
        actor=ALICE,
        key=f"holder-child-{uuid4()}",
    )
    assert child.status_code == 200, child.text
    child_ok = env.broadcast(child.json()["variant_id"], ALICE)
    assert child_ok.status_code == 200, child_ok.text
    assert "Holder rewrite original plus note" in env.feed_text()


def test_root_public_private_child_not_leaked_by_recipient_but_author_can_publish(env):
    offer = env.create_offer(
        text_template="Public root text", description="Public root text"
    )
    bought = env.purchase(offer["offer_id"])
    card_id = bought["card_id"]
    root_id = bought["variant_id"]

    # The root becomes public through a trusted system broadcast (the original
    # buyer-author still cannot publish it under the strict rule).
    env.service().broadcast_variant(
        variant_id=root_id,
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id="system",
    )
    assert "Public root text" in env.feed_text()

    # A private child rewrite by the buyer-author: the source root is already
    # public, so descendants follow the ordinary author/owner rule.
    child = env.post(
        "/news/variants/emit",
        {
            "card_id": card_id,
            "author_id": ALICE,
            "text": "Public root text - child annotation",
            "parent_variant_id": root_id,
        },
        actor=ALICE,
        key=f"pub-child-{uuid4()}",
    )
    assert child.status_code == 200, child.text
    child_id = child.json()["variant_id"]

    # A non-author private recipient can read the child but cannot publish it.
    env.deliver(child_id, to=CAROL, frm=ALICE)
    inbox = env.client.get(f"/news/inbox/{CAROL}", headers=env.auth(CAROL))
    assert inbox.status_code == 200 and "child annotation" in inbox.text
    carol_denied = env.broadcast(child_id, CAROL)
    assert carol_denied.status_code == 403, carol_denied.text
    assert "child annotation" not in env.feed_text()

    # Evidence permissions mirror the same refined rule: the recipient cannot
    # publicly disclose the private child, the author can.
    evidence = NewsEvidenceService(event_store=SqliteEventStore())
    assert (
        evidence.reference_variant(CAROL, variant_id=child_id)["item"]["permissions"][
            "public_disclosure"
        ]
        is False
    )
    assert (
        evidence.reference_variant(ALICE, variant_id=child_id)["item"]["permissions"][
            "public_disclosure"
        ]
        is True
    )

    # The author may publish their own rewrite once the root source is public.
    author_ok = env.broadcast(child_id, ALICE)
    assert author_ok.status_code == 200, author_ok.text
    assert "Public root text - child annotation" in env.feed_text()


def test_evidence_public_bypass_closed_private_proof_and_receipt_limits(env):
    offer = env.create_offer(
        text_template="Protected evidence original",
        description="Protected evidence original",
    )
    bought = env.purchase(offer["offer_id"])
    instance_id = bought["instance_id"]
    root_id = bought["variant_id"]
    svc = NewsEvidenceService(event_store=SqliteEventStore())

    ref = svc.reference_variant(ALICE, variant_id=root_id)
    assert ref["ok"] is True, ref
    assert ref["item"]["permissions"]["public_disclosure"] is False
    assert ref["item"]["permissions"]["hold"] is True

    pack = svc.build_pack(
        ALICE,
        items=[{"variant_id": root_id, "label": "protected original"}],
        purpose="DISPUTE",
        title="protected proof pack",
    )
    assert pack["ok"] is True, pack
    pack_id = pack["pack"]["pack_id"]
    item_id = pack["items"][0]["item_id"]

    # Evidence PUBLIC disclosure follows the holding rule: buyer-as-author
    # cannot publish the disclose:false original through an evidence pack.
    public_denied = svc.disclose(pack_id, actor_id=ALICE, scope_type="PUBLIC")
    assert public_denied.get("ok") is not True
    assert public_denied.get("status") == "UNAUTHORIZED"
    assert svc.get_pack(pack_id, CAROL).get("status") == "UNAUTHORIZED"

    # Limited-scope READERS disclosure remains available as private proof:
    # it requires only a current copy (hold), not public-disclosure right.
    readers = svc.disclose(
        pack_id, actor_id=ALICE, scope_type="READERS", reader_ids=[BOB]
    )
    assert readers["ok"] is True, readers
    assert readers["disclosed_item_ids"] == [item_id]
    bob_view = svc.get_pack(pack_id, BOB)
    assert bob_view["ok"] is True and bob_view["view"] == "DISCLOSED_PARTIAL"
    item = bob_view["items"][0]
    assert item["snapshot"]["text"] == "Protected evidence original"
    assert item["item_id"] == item_id
    assert item["snapshot"]["text_digest"] == _sha256_text("Protected evidence original")
    assert svc.get_pack(pack_id, DAVE).get("status") == "UNAUTHORIZED"

    # Same-source descendant (a rewrite) also cannot be released PUBLIC through
    # evidence while the protected root is still private.
    child = env.post(
        "/news/variants/emit",
        {
            "card_id": bought["card_id"],
            "author_id": ALICE,
            "text": "Protected evidence original - rewritten",
            "parent_variant_id": root_id,
        },
        actor=ALICE,
        key=f"ev-child-{uuid4()}",
    )
    assert child.status_code == 200, child.text
    child_id = child.json()["variant_id"]
    child_ref = svc.reference_variant(ALICE, variant_id=child_id)
    assert child_ref["ok"] is True, child_ref
    assert child_ref["item"]["permissions"]["public_disclosure"] is False
    child_pack = svc.build_pack(
        ALICE,
        items=[{"variant_id": child_id, "label": "protected rewrite"}],
        purpose="DISPUTE",
        title="protected child proof pack",
    )
    assert child_pack["ok"] is True, child_pack
    child_public = svc.disclose(
        child_pack["pack"]["pack_id"], actor_id=ALICE, scope_type="PUBLIC"
    )
    assert child_public.get("ok") is not True
    assert child_public.get("status") == "UNAUTHORIZED"
    child_readers = svc.disclose(
        child_pack["pack"]["pack_id"],
        actor_id=ALICE,
        scope_type="READERS",
        reader_ids=[BOB],
    )
    assert child_readers["ok"] is True, child_readers

    # A holder that does have disclose:true may publish through evidence too.
    disclosable_offer = env.create_offer(
        text_template="Disclosable evidence original",
        description="Disclosable evidence original",
        rights={"disclose": True},
    )
    disclosable = env.purchase(disclosable_offer["offer_id"])
    pack2 = svc.build_pack(
        ALICE,
        items=[{"variant_id": disclosable["variant_id"]}],
        purpose="DISPUTE",
        title="disclosable proof pack",
    )
    assert pack2["ok"] is True, pack2
    public_ok = svc.disclose(
        pack2["pack"]["pack_id"], actor_id=ALICE, scope_type="PUBLIC"
    )
    assert public_ok["ok"] is True, public_ok
    assert svc.get_pack(pack2["pack"]["pack_id"], CAROL)["ok"] is True

    # Inventory verification snapshot and purchase receipt are holder/party
    # private: another player gets the generic 404.
    verified = env.client.get(
        f"/news/inventory/{instance_id}/verify", headers=env.auth(ALICE)
    )
    assert verified.status_code == 200, verified.text
    vbody = verified.json()
    assert vbody["verified"] is True
    assert vbody["delivered_text_hash"] == _sha256_text("Protected evidence original")
    assert env.client.get(
        f"/news/inventory/{instance_id}/verify", headers=env.auth(BOB)
    ).status_code == 404

    receipt = env.client.get(
        f"/news/inventory/receipts/{bought['receipt_id']}", headers=env.auth(ALICE)
    )
    assert receipt.status_code == 200 and receipt.json()["verified"] is True
    assert env.client.get(
        f"/news/inventory/receipts/{bought['receipt_id']}", headers=env.auth(BOB)
    ).status_code == 404

    # Honest third-party boundary: the market purchase receipt/ledger id is
    # not an events/right_events row, so the existing evidence reference_receipt
    # resolver cannot verify it; the holder can only share the variant snapshot
    # (with server-derived digests) under a limited disclosure scope.
    ref_receipt = svc.reference_receipt(ALICE, event_id=bought["purchase_id"])
    assert ref_receipt.get("ok") is not True
    assert ref_receipt.get("status") == "UNAUTHORIZED"


def test_market_disclosure_rule_config_controls_allow_and_deny(env, monkeypatch):
    allow_offer = env.create_offer(
        text_template="Control allow text", description="Control allow text"
    )
    deny_offer = env.create_offer(
        text_template="Control deny text", description="Control deny text"
    )
    allow_bought = env.purchase(allow_offer["offer_id"])
    deny_bought = env.purchase(deny_offer["offer_id"])

    # Explicit legacy control: author/holder speech right applies.
    monkeypatch.setenv(MARKET_DISCLOSE_REQUIRES_RIGHT_ENV, "0")
    assert market_disclose_requires_right() is False
    allow = env.broadcast(allow_bought["variant_id"], ALICE)
    assert allow.status_code == 200, allow.text
    assert "Control allow text" in env.feed_text()

    # Explicit strict mode: the same buyer/author is refused.
    monkeypatch.setenv(MARKET_DISCLOSE_REQUIRES_RIGHT_ENV, "1")
    assert market_disclose_requires_right() is True
    deny = env.broadcast(deny_bought["variant_id"], ALICE)
    assert deny.status_code == 403, deny.text
    assert "Control deny text" not in env.feed_text()
