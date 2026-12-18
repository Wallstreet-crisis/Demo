"""P1.4 delivery semantics: IMMEDIATE, MANUAL activation and AUTO_CHAIN.

Each scenario runs through the real isolated room harness (real SQLite room,
ledger, event store, ownership, delivery and HTTP auth).  The tests lock:

* IMMEDIATE delivers the server-authored variant to the buyer only;
* MANUAL holds the card/instance without text until explicit activation, and
  activation is server-authored, idempotent, retryable and rollback-safe;
* AUTO_CHAIN refuses to charge without an explicit acknowledgement, declares
  its chain tree in the quote, and only expands the declared nodes; a system
  chain starts through the existing ``start_chain`` machinery.
"""

from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest

from news_market_test_support import MarketEnv, market_env, news_db  # noqa: F401
from ifrontier.infra.sqlite import db
from ifrontier.services.news import NewsService


def _count(sql: str, params: tuple = ()) -> int:
    row = db.get_connection().execute(sql, params).fetchone()
    return int(row[0]) if row is not None else 0


def _manual_item() -> list[dict]:
    return [
        {
            "kind": "RUMOR",
            "price_cash": 1200.0,
            "description": "manual server content",
            "requires_symbols": False,
            "trigger_mode": "MANUAL",
            "tags": ["manual"],
            "rarity": "UNCOMMON",
            "enabled": True,
        }
    ]


def _chain_tree_item() -> dict:
    return {
        "kind": "RUMOR",
        "price_cash": 5000.0,
        "description": "chain root content",
        "requires_symbols": False,
        "trigger_mode": "AUTO_CHAIN",
        "tags": ["chaincfg"],
        "rarity": "RARE",
        "chain_tree": [
            {
                "node_id": "node_1",
                "kind": "RUMOR",
                "text": "First leak",
                "scheduled_delay_seconds": 10,
                "activation_prob": 1.0,
                "symbols": ["BLUEGOLD"],
                "tags": ["leak"],
                "truth_payload": {"impact": "up"},
                "parent_node_id": None,
            },
            {
                "node_id": "node_2",
                "kind": "MAJOR_EVENT",
                "text": "Follow-up report",
                "scheduled_delay_seconds": 25,
                "activation_prob": 0.75,
                "symbols": ["BLUEGOLD"],
                "tags": ["report"],
                "truth_payload": {"impact": "stable"},
                "parent_node_id": "node_1",
            },
        ],
        "enabled": True,
    }


def test_immediate_purchase_delivers_only_to_buyer_for_the_quoted_item(market_env: MarketEnv) -> None:
    env = market_env
    offer = env.create_offer(
        kind="RUMOR",
        price_cash=900.0,
        delivery_mode="IMMEDIATE",
        text_template="immediate server content",
        description="immediate server content",
        tags=["imm"],
        stock_total=1,
    )
    bought = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"imm-{uuid4()}",
        body={"offer_id": offer["offer_id"]},
    )
    assert bought.status_code == 200, bought.text
    body = bought.json()
    assert body["delivery"]["delivered"] is True
    assert body["status"] == "ACTIVE"
    assert body["delivery_mode"] == "IMMEDIATE"

    alice_inbox = news_db.list_inbox(user_id=env.actors["alice"], limit=50)
    assert [it["text"] for it in alice_inbox] == ["immediate server content"]
    assert news_db.list_inbox(user_id=env.actors["bob"], limit=50) == []
    # Delivered exactly once; ownership is the buyer's.
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 1
    assert _count("SELECT COUNT(*) FROM news_deliveries WHERE delivery_reason = 'PURCHASED'") == 1
    assert news_db.get_card_owner(body["card_id"]) == env.actors["alice"]
    assert env.cash("alice") == pytest.approx(99_100.0)

    # A second purchase of the exhausted single instance is refused, not re-delivered.
    again = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"imm2-{uuid4()}",
        body={"offer_id": offer["offer_id"]},
    )
    assert again.status_code == 409, again.text
    assert "SOLD_OUT" in again.json()["detail"]
    assert env.cash("alice") == pytest.approx(99_100.0)
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 1


def test_manual_purchase_holds_instance_until_activation_delivers_server_text(market_env: MarketEnv) -> None:
    env = market_env
    env.set_room_store_items(_manual_item())
    offer = env.offer_id_from_catalog(kind="RUMOR")
    assert offer["delivery_mode"] == "MANUAL"
    assert offer["effects"]["delivery"] == "VARIANT_ON_ACTIVATION"
    assert offer["effects"]["delivered_to_buyer_on_purchase"] is False
    assert offer["rights"]["activate"] is True

    key = f"manual-buy-{uuid4()}"
    bought = env.post(
        "/news/market/purchase",
        actor="alice",
        key=key,
        body={"offer_id": offer["offer_id"], "max_price_cash": 1200.0},
    )
    assert bought.status_code == 200, bought.text
    body = bought.json()
    instance_id = body["instance_id"]
    assert body["variant_id"] is None
    assert body["status"] == "HELD"
    assert body["delivery_state"] == "PENDING"
    assert body["delivery"]["delivered"] is False
    assert body["delivery"]["reason"] == "MANUAL_PENDING_ACTIVATION"
    assert env.cash("alice") == pytest.approx(98_800.0)
    assert _count("SELECT COUNT(*) FROM news") == 1  # main card only
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 0
    assert news_db.get_card_owner(body["card_id"]) == env.actors["alice"]

    # The holding is findable in the independent inventory without any text yet.
    inv = env.get("/news/inventory", actor="alice")
    assert inv.status_code == 200, inv.text
    items = inv.json()["items"]
    assert len(items) == 1
    held = items[0]
    assert held["instance_id"] == instance_id
    assert held["card_id"] == body["card_id"]
    assert held["variant_id"] is None
    assert held["text"] is None
    assert held["has_text"] is False
    assert held["status"] == "HELD"
    assert held["activate_allowed"] is True
    assert held["resale_allowed"] is True
    assert held["rights"]["activate"] is True
    assert env.get(f"/news/inventory/{instance_id}/verify", actor="alice").json()["variant_present"] is False

    # Client text cannot replace the server-authored activation content.
    bad = env.post(
        f"/news/inventory/{instance_id}/activate",
        actor="alice",
        key=f"manual-bad-{uuid4()}",
        body={"text": "CLIENT HACKED TEXT"},
    )
    assert bad.status_code == 400, bad.text
    assert "CONTENT_OVERRIDE_NOT_ALLOWED" in bad.json()["detail"]
    assert _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 0
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 0

    # Explicit activation delivers the quoted text to the holder and keeps ownership.
    act_key = f"manual-act-{uuid4()}"
    activated = env.post(
        f"/news/inventory/{instance_id}/activate",
        actor="alice",
        key=act_key,
        body={},
    )
    assert activated.status_code == 200, activated.text
    act_body = activated.json()
    assert act_body["variant_id"]
    assert act_body["delivery_id"]
    assert act_body["text"] == "manual server content"
    assert act_body["status"] == "ACTIVE"
    assert act_body["instance"]["status"] == "ACTIVE"
    assert act_body["instance"]["activate_allowed"] is False
    assert act_body["instance"]["resale_allowed"] is True
    assert env.cash("alice") == pytest.approx(98_800.0)  # no second charge
    inbox = news_db.list_inbox(user_id=env.actors["alice"], limit=50)
    assert [it["text"] for it in inbox] == ["manual server content"]
    assert inbox[0]["delivery_reason"] == "MANUAL_ACTIVATION"
    assert news_db.get_card_owner(body["card_id"]) == env.actors["alice"]
    detail = env.get(f"/news/inventory/{instance_id}", actor="alice")
    assert detail.status_code == 200
    assert detail.json()["text"] == "manual server content"
    assert detail.json()["variant_id"] == act_body["variant_id"]

    # Same key replays the first response without a second variant/delivery.
    replay = env.post(
        f"/news/inventory/{instance_id}/activate",
        actor="alice",
        key=act_key,
        body={},
    )
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert replay.json() == act_body
    assert _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 1
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 1

    # A fresh key cannot activate twice.
    again = env.post(
        f"/news/inventory/{instance_id}/activate",
        actor="alice",
        key=f"manual-act2-{uuid4()}",
        body={},
    )
    assert again.status_code == 409, again.text
    assert "ALREADY_ACTIVATED" in again.json()["detail"]
    assert _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 1
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 1


def test_manual_activation_failure_rolls_back_and_retry_succeeds(
    market_env: MarketEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = market_env
    offer = env.create_offer(
        kind="RUMOR",
        price_cash=700.0,
        delivery_mode="MANUAL",
        text_template="manual rollback content",
        description="manual rollback content",
    )
    bought = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"mrb-buy-{uuid4()}",
        body={"offer_id": offer["offer_id"]},
    )
    assert bought.status_code == 200, bought.text
    instance_id = bought.json()["instance_id"]

    original_emit = NewsService.emit_variant
    calls = {"n": 0}

    def _flaky_emit(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("simulated activation failure")
        return original_emit(self, *args, **kwargs)

    monkeypatch.setattr(NewsService, "emit_variant", _flaky_emit)
    key = f"mrb-act-{uuid4()}"
    failed = env.post(
        f"/news/inventory/{instance_id}/activate",
        actor="alice",
        key=key,
        body={},
    )
    assert failed.status_code == 400, failed.text
    assert "simulated activation failure" in failed.json()["detail"]
    row = db.get_connection().execute(
        "SELECT status, variant_id, delivery_state FROM news_inventory_instances WHERE instance_id = ?",
        (instance_id,),
    ).fetchone()
    assert row is not None and row["status"] == "HELD" and row["variant_id"] is None and row["delivery_state"] == "PENDING"
    assert _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 0
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 0
    assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'ACTIVATION'") == 0
    assert _count("SELECT COUNT(*) FROM news_inventory_events WHERE event_type = 'ACTIVATED'") == 0
    from ifrontier.infra.sqlite import idempotency as idem

    assert idem.get_record(
        actor=env.actors["alice"],
        endpoint=f"POST /news/inventory/{instance_id}/activate",
        request_key=key,
    ) is None

    # Same key now succeeds exactly once.
    retried = env.post(
        f"/news/inventory/{instance_id}/activate",
        actor="alice",
        key=key,
        body={},
    )
    assert retried.status_code == 200, retried.text
    assert retried.headers.get("Idempotent-Replayed") is None
    assert retried.json()["variant_id"]
    assert _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 1
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 1
    assert _count("SELECT COUNT(*) FROM news_market_receipts WHERE receipt_type = 'ACTIVATION'") == 1
    assert env.cash("alice") == pytest.approx(99_300.0)


def test_auto_chain_tree_requires_ack_and_expands_only_declared_nodes(market_env: MarketEnv) -> None:
    env = market_env
    env.set_room_store_items([_chain_tree_item()])
    offer = env.offer_id_from_catalog(kind="RUMOR")
    assert offer["delivery_mode"] == "AUTO_CHAIN"
    assert offer["effects"]["delivery"] == "CHAIN_TREE"
    assert offer["effects"]["requires_ack"] is True
    assert offer["effects"]["declared"] is True
    preview = offer["effects"]["chain_preview"]
    assert [(n["node_id"], n["kind"], n["text"], n["scheduled_delay_seconds"]) for n in preview] == [
        ("node_1", "RUMOR", "First leak", 10),
        ("node_2", "MAJOR_EVENT", "Follow-up report", 25),
    ]
    assert preview[1]["parent_node_id"] == "node_1"
    assert offer["price_cash"] == pytest.approx(5000.0)

    # Without explicit acknowledgement nothing is charged or triggered.
    no_ack = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"chain-noack-{uuid4()}",
        body={"offer_id": offer["offer_id"], "max_price_cash": 5000.0},
    )
    assert no_ack.status_code == 409, no_ack.text
    assert "AUTO_CHAIN_ACK_REQUIRED" in no_ack.json()["detail"]
    assert env.cash("alice") == pytest.approx(100_000.0)
    assert _count("SELECT COUNT(*) FROM news") == 0
    assert _count("SELECT COUNT(*) FROM news_market_offers WHERE offer_id = ? AND status = 'OFFERED'", (offer["offer_id"],)) == 1

    bought = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"chain-buy-{uuid4()}",
        body={
            "offer_id": offer["offer_id"],
            "expected_price_cash": 5000.0,
            "accept_auto_chain": True,
            "symbols": ["BLUEGOLD"],
        },
    )
    assert bought.status_code == 200, bought.text
    body = bought.json()
    assert body["delivery_mode"] == "AUTO_CHAIN"
    assert body["chain_id"] is None
    assert body["status"] == "ACTIVE"
    assert body["delivery_state"] == "DELIVERED"
    assert body["chain"]["mode"] == "CHAIN_TREE"
    assert body["chain"]["node_count"] == 2
    assert body["variant_id"]
    assert env.cash("alice") == pytest.approx(95_000.0)

    root_id = body["card_id"]
    rows = [dict(r) for r in db.get_connection().execute("SELECT * FROM news WHERE variant_id IS NULL").fetchall()]
    assert len(rows) == 3
    root = news_db.get_main_card(root_id)
    assert root is not None
    assert root.kind == "RUMOR"
    assert "store_chain_root" in root.tags
    assert "chaincfg" in root.tags
    assert news_db.get_card_owner(root_id) == env.actors["alice"]

    children = [r for r in rows if r["parent_card_id"] == root_id]
    assert len(children) == 1
    first = children[0]
    assert first["kind"] == "RUMOR"
    assert first["scheduled_at"] is not None
    assert "store_chain" in news_db.get_main_card(first["card_id"]).tags
    second_rows = [r for r in rows if r["parent_card_id"] == first["card_id"]]
    assert len(second_rows) == 1
    second = second_rows[0]
    assert second["kind"] == "MAJOR_EVENT"
    t1 = datetime.fromisoformat(first["scheduled_at"])
    t2 = datetime.fromisoformat(second["scheduled_at"])
    assert (t2 - t1).total_seconds() == pytest.approx(25.0)
    second_card = news_db.get_main_card(second["card_id"])
    assert second_card is not None
    assert abs(float(second_card.activation_prob) - 0.75) < 1e-6
    assert second_card.truth_payload.get("purchase_event_id") == body["purchase_id"]
    assert second_card.truth_payload.get("chain_node_id") == "node_2"
    assert second_card.truth_payload.get("parent_chain_node_id") == "node_1"

    # Only the declared root was delivered; children stay scheduled until the tick.
    inbox = news_db.list_inbox(user_id=env.actors["alice"], limit=50)
    assert [it["text"] for it in inbox] == ["chain root content"]
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 1
    assert _count("SELECT COUNT(*) FROM news_inventory_instances") == 1
    inv = env.get("/news/inventory", actor="alice").json()["items"][0]
    assert inv["card_id"] == root_id
    assert inv["chain"]["mode"] == "CHAIN_TREE"
    assert inv["chain"]["node_count"] == 2
    assert inv["text"] == "chain root content"


def test_auto_chain_system_chain_requires_ack_then_starts_chain(market_env: MarketEnv) -> None:
    env = market_env
    offer = env.create_offer(
        kind="MAJOR_EVENT",
        price_cash=4000.0,
        delivery_mode="AUTO_CHAIN",
        text_template="system chain root",
        description="system chain root",
        chain_kind="MAJOR_EVENT",
        chain_defaults={
            "t0_seconds": 60,
            "omen_interval_seconds": 10,
            "abort_probability": 0.0,
            "grant_count": 2,
            "seed": 7,
        },
        requires_symbols=False,
        rights={"resale": True, "intervene": False},
    )
    assert offer["effects"]["delivery"] == "SYSTEM_CHAIN"
    assert offer["effects"]["requires_ack"] is True
    assert offer["effects"]["chain_kind"] == "MAJOR_EVENT"
    assert offer["effects"]["chain_defaults"]["seed"] == 7
    assert offer["effects"]["chain_preview"] == []

    no_ack = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"sys-noack-{uuid4()}",
        body={"offer_id": offer["offer_id"]},
    )
    assert no_ack.status_code == 409, no_ack.text
    assert "AUTO_CHAIN_ACK_REQUIRED" in no_ack.json()["detail"]
    assert env.cash("alice") == pytest.approx(100_000.0)
    assert _count("SELECT COUNT(*) FROM news_chains") == 0
    assert _count("SELECT COUNT(*) FROM news") == 0

    bought = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"sys-buy-{uuid4()}",
        body={
            "offer_id": offer["offer_id"],
            "expected_price_cash": 4000.0,
            "accept_auto_chain": True,
            "symbols": ["BLUEGOLD"],
        },
    )
    assert bought.status_code == 200, bought.text
    body = bought.json()
    assert body["chain_id"]
    assert body["variant_id"] is None
    assert body["delivery_state"] == "CHAIN_STARTED"
    assert body["status"] == "ACTIVE"
    assert body["chain"]["mode"] == "SYSTEM_CHAIN"
    assert body["chain"]["chain_kind"] == "MAJOR_EVENT"
    assert env.cash("alice") == pytest.approx(96_000.0)

    chain_row = db.get_connection().execute(
        "SELECT chain_id, root_card_id, kind, seed, grant_count FROM news_chains WHERE chain_id = ?",
        (body["chain_id"],),
    ).fetchone()
    assert chain_row is not None
    assert chain_row["root_card_id"] == body["card_id"]
    assert chain_row["kind"] == "MAJOR_EVENT"
    assert int(chain_row["seed"]) == 7
    card = news_db.get_main_card(body["card_id"])
    assert card is not None and card.kind == "MAJOR_EVENT"
    assert "chain" in card.tags
    assert news_db.get_card_owner(body["card_id"]) == env.actors["alice"]
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 0
    inv = env.get("/news/inventory", actor="alice").json()["items"][0]
    assert inv["instance_id"] == body["instance_id"]
    assert inv["card_id"] == body["card_id"]
    assert inv["variant_id"] is None
    assert inv["text"] is None
    assert inv["chain_id"] == body["chain_id"]
    assert inv["delivery_state"] == "CHAIN_STARTED"
