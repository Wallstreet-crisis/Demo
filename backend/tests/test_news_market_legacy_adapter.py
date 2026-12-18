"""Legacy store adapters for the lead's ``/news/store/*`` integration.

The old routes are not edited in this branch section; these tests exercise the
adapter functions directly against the real isolated room so the lead can wire
``api.py`` with confidence.  They lock the compatibility contract:

* old catalog field names are present (plus new offer/quote fields);
* a kind-only legacy purchase never uses the request price, resolves a unique
  server quote and still returns the legacy response fields;
* blueprint kinds absent from the random shelf are quoted server-side;
* multiple same-kind quotes with different price/content are refused
  (``AMBIGUOUS_OFFER``) instead of picking the first;
* AUTO_CHAIN still requires an explicit acknowledgement from the caller.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from news_market_test_support import MarketEnv, market_env  # noqa: F401
from ifrontier.app.market_inventory_api import (
    activate_card_holding,
    legacy_store_purchase_handler,
    market_catalog_for_room,
    market_purchase_for_room,
    transfer_card_holding,
)
from ifrontier.infra.sqlite import news as news_db
from ifrontier.services.news_market import MarketError

OLD_CATALOG_FIELDS = {
    "kind",
    "price_cash",
    "requires_symbols",
    "trigger_mode",
    "chain_kind",
    "preview_text",
    "description",
    "rarity",
    "faction",
    "default_ttl_hours",
    "preview_image_uri",
    "tags",
    "symbol",
    "chain_defaults",
}


def test_legacy_catalog_shape_and_kind_purchase_uses_server_price(market_env: MarketEnv) -> None:
    env = market_env
    env.set_room_store_items(
        [
            {
                "kind": "RUMOR",
                "price_cash": 7777.0,
                "description": "legacy scenario item",
                "requires_symbols": True,
                "trigger_mode": "MANUAL",
                "tags": ["scenario", "store"],
                "rarity": "EPIC",
                "chain_kind": None,
                "chain_defaults": {"seed": 17, "grant_count": 2},
                "enabled": True,
            }
        ]
    )
    catalog = market_catalog_for_room(env.actors["alice"], force_refresh=True)
    assert catalog["items"]
    item = catalog["items"][0]
    assert OLD_CATALOG_FIELDS <= set(item)
    assert item["kind"] == "RUMOR"
    assert item["price_cash"] == pytest.approx(7777.0)
    assert item["requires_symbols"] is True
    assert item["trigger_mode"] == "MANUAL"
    assert item["chain_kind"] == "RUMOR"
    assert item["tags"] == ["scenario", "store"]
    assert item["rarity"] == "EPIC"
    assert item["symbol"] == item["assigned_symbol"]
    assert item["preview_text"]
    # New offer fields travel alongside the old names.
    assert item["offer_id"] and item["shelf_item_id"] and item["content_hash"]

    # The legacy request price is only a budget; 1.0 cannot buy a 7777 item.
    with pytest.raises(MarketError) as excinfo:
        market_purchase_for_room(
            env.actors["alice"],
            kind="RUMOR",
            price_cash=1.0,
            symbols=["BLUEGOLD"],
        )
    assert "PRICE_ABOVE_BUDGET" in str(excinfo.value)
    assert env.cash("alice") == pytest.approx(100_000.0)

    bought = market_purchase_for_room(
        env.actors["alice"],
        kind="RUMOR",
        price_cash=8000.0,
        symbols=["BLUEGOLD"],
        request_key=f"legacy-buy-{uuid4()}",
    )
    assert {"kind", "buyer_user_id", "card_id", "variant_id", "chain_id"} <= set(bought)
    assert bought["kind"] == "RUMOR"
    assert bought["buyer_user_id"] == env.actors["alice"]
    assert bought["card_id"] and bought["variant_id"] is None and bought["chain_id"] is None
    assert bought["price_cash"] == pytest.approx(7777.0)
    assert bought["charged_cash"] == pytest.approx(7777.0)
    assert env.cash("alice") == pytest.approx(100_000.0 - 7777.0)


def test_legacy_blueprint_kind_purchase_repeatable(market_env: MarketEnv) -> None:
    env = market_env
    catalog = market_catalog_for_room(env.actors["alice"], force_refresh=True)
    kinds = [it["kind"] for it in catalog["items"]]
    assert len(kinds) == len(set(kinds))
    for item in catalog["items"]:
        assert OLD_CATALOG_FIELDS <= set(item)

    with pytest.raises(MarketError) as low:
        market_purchase_for_room(env.actors["alice"], kind="RUMOR", price_cash=50.0)
    assert "PRICE_ABOVE_BUDGET" in str(low.value)
    assert env.cash("alice") == pytest.approx(100_000.0)

    first = market_purchase_for_room(env.actors["alice"], kind="RUMOR", price_cash=5000.0)
    assert first["kind"] == "RUMOR" and first["card_id"] and first["variant_id"]
    first_price = float(first["price_cash"])
    assert 1500.0 <= first_price <= 3000.0  # server shelf price, never the 5000 budget
    assert env.cash("alice") == pytest.approx(100_000.0 - first_price)

    # The first quote's single instance is sold out; a second kind-only purchase
    # gets a fresh server quote (still at the blueprint server price, not 5000).
    second = market_purchase_for_room(env.actors["alice"], kind="RUMOR", price_cash=5000.0)
    assert second["card_id"] != first["card_id"]
    assert second["price_cash"] == pytest.approx(2000.0)
    assert env.cash("alice") == pytest.approx(100_000.0 - first_price - 2000.0)


def test_legacy_ambiguous_same_kind_quotes_require_offer_id(market_env: MarketEnv) -> None:
    env = market_env
    env.set_room_store_items(
        [
            {
                "kind": "RUMOR",
                "price_cash": 1111.0,
                "description": "legacy alpha",
                "trigger_mode": "IMMEDIATE",
                "enabled": True,
            },
            {
                "kind": "RUMOR",
                "price_cash": 2222.0,
                "description": "legacy beta",
                "trigger_mode": "IMMEDIATE",
                "enabled": True,
            },
        ]
    )
    catalog = market_catalog_for_room(env.actors["alice"], force_refresh=True)
    same_kind = [it for it in catalog["items"] if it["kind"] == "RUMOR"]
    assert len(same_kind) == 2
    with pytest.raises(MarketError) as excinfo:
        market_purchase_for_room(env.actors["alice"], kind="RUMOR", price_cash=9999.0)
    assert "AMBIGUOUS_OFFER" in str(excinfo.value)
    assert env.cash("alice") == pytest.approx(100_000.0)

    # Passing the specific offer locks the price/content.
    target = next(it for it in same_kind if it["price_cash"] == 2222.0)
    bought = market_purchase_for_room(
        env.actors["alice"],
        offer_id=target["offer_id"],
        price_cash=9999.0,
        request_key=f"legacy-offer-{uuid4()}",
    )
    assert bought["price_cash"] == pytest.approx(2222.0)
    assert env.cash("alice") == pytest.approx(100_000.0 - 2222.0)


def test_legacy_auto_chain_requires_explicit_ack_from_caller(market_env: MarketEnv) -> None:
    env = market_env
    env.set_room_store_items(
        [
            {
                "kind": "RUMOR",
                "price_cash": 3000.0,
                "description": "legacy chain root",
                "trigger_mode": "AUTO_CHAIN",
                "requires_symbols": False,
                "enabled": True,
                "chain_tree": [
                    {
                        "node_id": "node_1",
                        "kind": "RUMOR",
                        "text": "declared child",
                        "scheduled_delay_seconds": 5,
                        "parent_node_id": None,
                    }
                ],
            }
        ]
    )
    catalog = market_catalog_for_room(env.actors["alice"], force_refresh=True)
    item = catalog["items"][0]
    assert item["trigger_mode"] == "AUTO_CHAIN"
    assert item["effects"]["requires_ack"] is True
    assert len(item["effects"]["chain_preview"]) == 1

    with pytest.raises(MarketError) as excinfo:
        market_purchase_for_room(env.actors["alice"], kind="RUMOR", price_cash=3000.0)
    assert "AUTO_CHAIN_ACK_REQUIRED" in str(excinfo.value)
    assert env.cash("alice") == pytest.approx(100_000.0)

    bought = market_purchase_for_room(
        env.actors["alice"],
        kind="RUMOR",
        price_cash=3000.0,
        accept_auto_chain=True,
        request_key=f"legacy-chain-{uuid4()}",
    )
    assert bought["card_id"] and bought["variant_id"] and bought["chain_id"] is None
    assert bought["chain"]["mode"] == "CHAIN_TREE"
    assert bought["chain"]["node_count"] == 1
    assert env.cash("alice") == pytest.approx(97_000.0)


def test_legacy_handler_keeps_endpoint_idempotency_and_token_identity(market_env: MarketEnv) -> None:
    env = market_env
    env.set_room_store_items(
        [
            {
                "kind": "RUMOR",
                "price_cash": 7777.0,
                "description": "legacy handler item",
                "requires_symbols": True,
                "trigger_mode": "MANUAL",
                "tags": ["legacy"],
                "rarity": "EPIC",
                "enabled": True,
            }
        ]
    )
    request = SimpleNamespace(headers={"x-player-token": env.tokens[env.actors["alice"]], "x-room-id": env.room})
    fields = {
        "buyer_user_id": env.actors["alice"],
        "kind": "RUMOR",
        "price_cash": 8000.0,
        "symbols": ["BLUEGOLD"],
        "initial_text": "ignored client text",
        "request_id": f"legacy-key-{uuid4()}",
    }
    first = asyncio.run(legacy_store_purchase_handler(fields, request))
    assert isinstance(first, dict), first
    assert set(first) == {"kind", "buyer_user_id", "card_id", "variant_id", "chain_id"}
    assert first["card_id"] and first["variant_id"] is None and first["chain_id"] is None
    assert env.cash("alice") == pytest.approx(100_000.0 - 7777.0)
    card = news_db.get_main_card(first["card_id"])
    assert card is not None and card.tags == ["legacy"]

    # Same request_id replays the first response; no second charge or card.
    replay = asyncio.run(legacy_store_purchase_handler(fields, request))
    assert hasattr(replay, "status_code") and replay.status_code == 200
    assert replay.headers.get("Idempotent-Replayed") == "true"
    assert env.cash("alice") == pytest.approx(100_000.0 - 7777.0)
    assert news_db.get_main_card(first["card_id"]) is not None

    # Same key with a different payload conflicts without side effects.
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as conflict:
        asyncio.run(legacy_store_purchase_handler({**fields, "price_cash": 9000.0}, request))
    assert conflict.value.status_code == 409
    assert "IDEMPOTENCY_KEY_CONFLICT" in conflict.value.detail
    assert env.cash("alice") == pytest.approx(100_000.0 - 7777.0)

    # A token for another player cannot buy under the claimed buyer identity.
    bob_request = SimpleNamespace(headers={"x-player-token": env.tokens[env.actors["bob"]], "x-room-id": env.room})
    with pytest.raises(Exception) as excinfo:
        asyncio.run(legacy_store_purchase_handler({**fields, "request_id": f"other-{uuid4()}"}, bob_request))
    assert "does not match" in str(excinfo.value)
    assert env.cash("bob") == pytest.approx(100_000.0)


def test_legacy_activation_and_transfer_bridges_use_inventory_service(market_env: MarketEnv) -> None:
    env = market_env
    manual = env.create_offer(
        kind="RUMOR",
        price_cash=600.0,
        delivery_mode="MANUAL",
        text_template="bridge server text",
        description="bridge server text",
    )
    bought = market_purchase_for_room(
        env.actors["alice"],
        offer_id=manual["offer_id"],
        request_key=f"bridge-buy-{uuid4()}",
    )
    instance_id = bought["instance_id"]
    card_id = bought["card_id"]
    assert bought["variant_id"] is None

    with pytest.raises(MarketError) as override:
        activate_card_holding(card_id, env.actors["alice"], text="CLIENT TEXT")
    assert "CONTENT_OVERRIDE_NOT_ALLOWED" in str(override.value)

    activated = activate_card_holding(card_id, env.actors["alice"], text=None)
    assert activated["variant_id"] and activated["delivery_id"]
    assert activated["event_id"] and activated["correlation_id"]
    assert activated["text"] == "bridge server text"
    assert activated["instance"]["instance_id"] == instance_id
    assert activated["status"] == "ACTIVE"
    assert [it["text"] for it in news_db.list_inbox(user_id=env.actors["alice"], limit=50)] == [
        "bridge server text"
    ]

    war = env.create_offer(
        kind="WORLD_EVENT",
        price_cash=1500.0,
        delivery_mode="IMMEDIATE",
        text_template="bridge war card",
        description="bridge war card",
        rights={
            "hold": True,
            "resale": True,
            "cite": True,
            "verify": True,
            "disclose": True,
            "intervene": True,
            "intervention_kind": "WORLD_WAR_LAUNCH",
        },
    )
    war_bought = market_purchase_for_room(
        env.actors["alice"],
        offer_id=war["offer_id"],
        request_key=f"bridge-war-{uuid4()}",
    )
    transferred = transfer_card_holding(
        war_bought["card_id"],
        env.actors["alice"],
        env.actors["bob"],
        price_cash=1200.0,
    )
    assert transferred["event_id"] and transferred["correlation_id"]
    assert transfer_event_owner(env, war_bought["card_id"]) == env.actors["bob"]
    assert env.cash("bob") == pytest.approx(98_800.0)
    assert env.get("/news/inventory", actor="bob").json()["items"][0]["instance_id"] == war_bought["instance_id"]


def transfer_event_owner(env: MarketEnv, card_id: str) -> str:
    return str(news_db.get_card_owner(card_id))
