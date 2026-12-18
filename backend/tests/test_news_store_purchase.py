from __future__ import annotations

from datetime import datetime, timezone
import sys
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app.main import app
from ifrontier.app.room_meta import RoomGameSettings, create_or_update_room_meta
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot, list_ledger_entries
from ifrontier.infra.sqlite.news import get_main_card, get_variant
from ifrontier.infra.sqlite.news_market import list_instances_by_card

client = TestClient(app)


class _FakeEvent:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload

    def model_dump(self) -> dict[str, object]:
        return dict(self._payload)


def _store_item(kind: str = "RUMOR", price: float = 2000.0, **overrides) -> dict:
    """One server-quoted room store item used to pin the legacy store price."""
    item = {
        "kind": kind,
        "price_cash": float(price),
        "description": "server quoted content",
        "requires_symbols": False,
        "trigger_mode": "IMMEDIATE",
        "tags": [],
        "rarity": "COMMON",
        "enabled": True,
    }
    item.update(overrides)
    return item


def _set_default_store(items: list[dict]) -> None:
    """Configure the default room's store so the legacy route has a fixed quote."""
    create_or_update_room_meta(
        "default",
        "host",
        name="legacy store test room",
        game_settings=RoomGameSettings(news_store_items=items),
    )


def _latest_offer(buyer: str, kind: str = "RUMOR"):
    return get_connection().execute(
        "SELECT offer_id, price_cash, status, stock_remaining, source "
        "FROM news_market_offers WHERE buyer_user_id = ? AND kind = ? "
        "ORDER BY rowid DESC LIMIT 1",
        (buyer, kind),
    ).fetchone()


def _patch_market_services(monkeypatch, *, chain_starter=None) -> None:
    """Inject a controlled chain starter into the legacy purchase boundary."""
    from ifrontier.app import market_inventory_api as market_api
    from ifrontier.infra.sqlite.event_store import SqliteEventStore
    from ifrontier.services.news import NewsService
    from ifrontier.services.news_inventory import NewsInventoryService
    from ifrontier.services.news_market import NewsMarketService

    def _services():
        news = NewsService(SqliteEventStore())
        market = NewsMarketService(
            news, event_store=SqliteEventStore(), chain_starter=chain_starter
        )
        return market, NewsInventoryService(news, event_store=SqliteEventStore())

    monkeypatch.setattr(market_api, "_services", _services)


def test_news_store_purchase_delivers_only_to_buyer_and_spends_cash() -> None:
    buyer = f"user:purchase:buyer:{uuid4()}"
    other = f"user:purchase:other:{uuid4()}"

    _set_default_store([_store_item(price=30.0, description="server quoted rumor", tags=["purchased"])])
    create_account(buyer, owner_type="user", initial_cash=3100.0)

    # Ensure other user exists in graph
    resp = client.post("/social/follow", json={"follower_id": other, "followee_id": buyer})
    assert resp.status_code == 200

    # The catalog exposes the authoritative server price (30), independent of
    # any price the buyer might send later.
    catalog = client.get("/news/store/catalog", params={"user_id": buyer, "force_refresh": True})
    assert catalog.status_code == 200, catalog.text
    rumor_items = [item for item in catalog.json()["items"] if item["kind"] == "RUMOR"]
    assert len(rumor_items) == 1
    assert rumor_items[0]["price_cash"] == 30.0

    # Request price_cash is only a maximum budget: 10 < server price -> refused
    # with no charge, no card and no delivery.
    low_budget = client.post(
        "/news/store/purchase",
        json={
            "buyer_user_id": buyer,
            "kind": "RUMOR",
            "price_cash": 10.0,
            "symbols": ["ABC"],
            "tags": ["purchased"],
            "initial_text": "hello",
        },
    )
    assert low_budget.status_code == 409, low_budget.text
    assert "PRICE_ABOVE_BUDGET" in low_budget.json()["detail"]
    assert abs(float(get_snapshot(buyer).cash) - 3100.0) < 1e-6
    assert list_ledger_entries(account_id=buyer, limit=10) == []

    # A budget above the quote (999) never becomes the charge: the server price
    # (30) is debited and the server-authored content is delivered.
    resp = client.post(
        "/news/store/purchase",
        json={
            "buyer_user_id": buyer,
            "kind": "RUMOR",
            "price_cash": 999.0,
            "symbols": ["ABC"],
            "tags": ["purchased"],
            "initial_text": "hello",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["card_id"]
    assert body["variant_id"]

    snap = get_snapshot(buyer)
    assert abs(float(snap.cash) - 3070.0) < 1e-6
    ledger = [e for e in list_ledger_entries(account_id=buyer, limit=10) if e["asset_type"] == "CASH"]
    assert len(ledger) == 1
    assert abs(float(ledger[0]["delta"]) + 30.0) < 1e-6
    quote = _latest_offer(buyer, "RUMOR")
    assert quote is not None
    assert abs(float(quote["price_cash"]) - 30.0) < 1e-6
    assert quote["status"] == "SOLD_OUT" and int(quote["stock_remaining"]) == 0

    inbox_buyer = client.get(f"/news/inbox/{buyer}?limit=50")
    assert inbox_buyer.status_code == 200
    items = inbox_buyer.json()["items"]
    assert items
    assert any(i["delivery_reason"] == "PURCHASED" for i in items)
    assert any(i["variant_id"] == body["variant_id"] for i in items)
    assert any(i["text"] == "server quoted rumor" for i in items)

    inbox_other = client.get(f"/news/inbox/{other}?limit=50")
    assert inbox_other.status_code == 200
    assert inbox_other.json()["items"] == []


def test_news_store_purchase_fails_when_insufficient_cash() -> None:
    buyer = f"user:purchase:poor:{uuid4()}"
    # Server price 4000; buyer has 3000 (above the bankruptcy line, below the
    # quote), so the refusal must be insufficient cash, not a discounted sale.
    _set_default_store([_store_item(price=4000.0, description="pricey server rumor")])
    create_account(buyer, owner_type="user", initial_cash=3000.0)

    catalog = client.get("/news/store/catalog", params={"user_id": buyer, "force_refresh": True})
    assert catalog.status_code == 200, catalog.text
    assert catalog.json()["items"][0]["price_cash"] == 4000.0

    # The 9000 budget covers the server price; the charge still fails on cash.
    resp = client.post(
        "/news/store/purchase",
        json={
            "buyer_user_id": buyer,
            "kind": "RUMOR",
            "price_cash": 9000.0,
            "initial_text": "hello",
        },
    )
    assert resp.status_code == 400, resp.text
    assert "insufficient cash" in resp.json()["detail"]
    assert get_snapshot(buyer).cash == 3000.0
    assert list_ledger_entries(account_id=buyer, limit=10) == []
    quote = _latest_offer(buyer, "RUMOR")
    assert quote is not None
    assert abs(float(quote["price_cash"]) - 4000.0) < 1e-6
    assert quote["status"] == "OFFERED" and int(quote["stock_remaining"]) == 1


def test_bankrupt_buyer_cannot_purchase_even_when_cash_covers_price() -> None:
    buyer = f"user:purchase:bankrupt:{uuid4()}"
    create_account(buyer, owner_type="user", initial_cash=100.0)
    response = client.post("/news/store/purchase", json={
        "buyer_user_id": buyer, "kind": "RUMOR", "price_cash": 10.0, "initial_text": "hello",
    })
    assert response.status_code == 403
    assert "PLAYER_BANKRUPT" in response.json()["detail"]
    assert get_snapshot(buyer).cash == 100.0
    assert list_ledger_entries(account_id=buyer, limit=10) == []


def test_news_store_purchase_rejects_missing_symbols_for_symbol_required_kind() -> None:
    buyer = f"user:purchase:symbols:{uuid4()}"
    create_account(buyer, owner_type="user", initial_cash=100000.0)

    resp = client.post(
        "/news/store/purchase",
        json={
            "buyer_user_id": buyer,
            "kind": "LEAK",
            "price_cash": 15000.0,
            "initial_text": "hello",
        },
    )
    assert resp.status_code == 400
    assert "symbols required" in resp.json()["detail"]
    assert get_snapshot(buyer).cash == 100000.0
    assert list_ledger_entries(account_id=buyer, limit=10) == []


def test_news_store_purchase_major_event_broadcasts_chain_events(monkeypatch) -> None:
    from ifrontier.app import api as api_module

    buyer = f"user:purchase:major:{uuid4()}"
    _set_default_store(
        [
            _store_item(
                kind="MAJOR_EVENT",
                price=100000.0,
                description="breaking",
                requires_symbols=True,
                trigger_mode="AUTO_CHAIN",
                tags=["news"],
                rarity="EPIC",
                chain_kind="MAJOR_EVENT",
                chain_defaults={
                    "t0_seconds": 60,
                    "omen_interval_seconds": 10,
                    "abort_probability": 0.0,
                    "grant_count": 2,
                    "seed": 7,
                },
            )
        ]
    )
    create_account(buyer, owner_type="user", initial_cash=200000.0)

    calls: list[tuple[list[str], dict[str, object]]] = []
    chain_calls: list[dict[str, object]] = []

    async def _fake_broadcast_many(channel: list[str], payload: dict[str, object]) -> None:
        calls.append((list(channel), dict(payload)))

    def _fake_start_chain(**kwargs):
        chain_calls.append(dict(kwargs))
        return {
            "chain_id": f"chain:{uuid4()}",
            "major_card_id": f"card:{uuid4()}",
            "card_created_event": _FakeEvent({"event_type": "news.card_created", "source": "test"}),
            "chain_started_event": _FakeEvent({"event_type": "news.chain_started", "source": "test"}),
            "t0_at": datetime.now(timezone.utc),
        }

    _patch_market_services(monkeypatch, chain_starter=_fake_start_chain)
    monkeypatch.setattr(api_module.hub, "broadcast_many", _fake_broadcast_many)

    request_body = {
        "buyer_user_id": buyer,
        "kind": "MAJOR_EVENT",
        # A budget far above the 100000 quote: it must not become the charge.
        "price_cash": 250000.0,
        "symbols": ["BLUEGOLD"],
        "initial_text": "breaking",
    }

    # AUTO_CHAIN without the explicit acknowledgement must not charge or trigger.
    no_ack = client.post("/news/store/purchase", json=request_body)
    assert no_ack.status_code == 409, no_ack.text
    assert "AUTO_CHAIN_ACK_REQUIRED" in no_ack.json()["detail"]
    assert get_snapshot(buyer).cash == 200000.0
    assert chain_calls == []
    assert calls == []

    resp = client.post(
        "/news/store/purchase",
        json={**request_body, "accept_auto_chain": True},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["chain_id"] and body["chain_id"].startswith("chain:")
    assert abs(float(get_snapshot(buyer).cash) - 100000.0) < 1e-6
    assert chain_calls, "expected the declared chain starter to be called"
    assert chain_calls[0]["kind"] == "MAJOR_EVENT"
    assert chain_calls[0]["seed"] == 7
    ledger = [e for e in list_ledger_entries(account_id=buyer, limit=10) if e["asset_type"] == "CASH"]
    assert len(ledger) == 1
    assert abs(float(ledger[0]["delta"]) + 100000.0) < 1e-6

    event_types = [payload.get("event_type") for _channel, payload in calls]
    assert "news.card_created" in event_types
    assert "news.chain_started" in event_types


def test_news_store_purchase_manual_item_activates_only_when_requested() -> None:
    buyer = f"user:purchase:manual:{uuid4()}"
    # Server quote is MANUAL at 2000; the 5000 request price is only a budget.
    _set_default_store(
        [
            _store_item(
                price=2000.0,
                description="manual server item",
                trigger_mode="MANUAL",
                tags=["manual"],
                rarity="UNCOMMON",
            )
        ]
    )
    create_account(buyer, owner_type="user", initial_cash=100000.0)

    resp = client.post(
        "/news/store/purchase",
        json={
            "buyer_user_id": buyer,
            "kind": "RUMOR",
            "price_cash": 5000.0,
            "symbols": ["ABC"],
            "initial_text": "manual item",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["card_id"]
    assert body["variant_id"] is None
    assert body["chain_id"] is None
    assert abs(float(get_snapshot(buyer).cash) - 98000.0) < 1e-6

    holdings = list_instances_by_card(body["card_id"])
    assert len(holdings) == 1
    assert holdings[0]["status"] == "HELD"
    assert holdings[0]["variant_id"] is None

    activated = client.post(
        f"/news/cards/{body['card_id']}/activate",
        json={"actor_id": buyer, "text": "manual activation text"},
    )
    assert activated.status_code == 200, activated.text
    activated_body = activated.json()
    assert activated_body["variant_id"]
    assert activated_body["delivery_id"]
    assert abs(float(get_snapshot(buyer).cash) - 98000.0) < 1e-6  # activation is free

    # The holding is now active and the delivered text is the server-quoted
    # content, not the client's activation text.
    holdings = list_instances_by_card(body["card_id"])
    assert len(holdings) == 1
    assert holdings[0]["status"] == "ACTIVE"
    assert holdings[0]["variant_id"] == activated_body["variant_id"]
    variant = get_variant(activated_body["variant_id"])
    assert variant is not None and variant["text"] == "manual server item"
    inbox = client.get(f"/news/inbox/{buyer}?limit=50").json()["items"]
    assert any(
        i["variant_id"] == activated_body["variant_id"] and i["text"] == "manual server item"
        for i in inbox
    )


def test_studio_news_update_card_rewrites_tree_fields() -> None:
    actor = "author"
    card_resp = client.post(
        "/news/cards",
        json={
            "actor_id": actor,
            "kind": "RUMOR",
            "symbols": ["TREE"],
            "tags": ["old"],
            "scenario_id": "scenario:tree-a",
        },
    )
    assert card_resp.status_code == 200, card_resp.text
    card_id = card_resp.json()["card_id"]

    update_resp = client.patch(
        f"/studio/news/cards/{card_id}",
        json={
            "actor_id": actor,
            "kind": "LEAK",
            "symbols": ["TREE", "ROOT"],
            "tags": ["updated", "branch"],
            "parent_card_id": f"parent:{uuid4()}",
            "activation_prob": 0.5,
            "scheduled_at": datetime.now(timezone.utc).isoformat(),
            "scenario_id": "scenario:tree-b",
        },
    )
    assert update_resp.status_code == 200, update_resp.text

    card = get_main_card(card_id)
    assert card is not None
    assert card.kind == "LEAK"
    assert card.symbols == ["TREE", "ROOT"]
    assert card.tags == ["updated", "branch"]
    assert card.parent_card_id is not None
    assert abs(float(card.activation_prob) - 0.5) < 1e-6
    assert card.scenario_id == "scenario:tree-b"


def test_news_store_purchase_auto_chain_can_bind_other_chain_kind(monkeypatch) -> None:
    from ifrontier.app import api as api_module

    buyer = f"user:purchase:auto-chain:{uuid4()}"
    _set_default_store(
        [
            _store_item(
                price=2000.0,
                description="auto chain bind",
                trigger_mode="AUTO_CHAIN",
                tags=["chain"],
                chain_kind="WORLD_EVENT",
                chain_defaults={
                    "t0_seconds": 45,
                    "omen_interval_seconds": 10,
                    "abort_probability": 0.2,
                    "grant_count": 2,
                    "seed": 11,
                },
            )
        ]
    )
    create_account(buyer, owner_type="user", initial_cash=200000.0)

    calls: list[dict[str, object]] = []

    def _fake_start_chain(**kwargs):
        calls.append(dict(kwargs))
        return {
            "chain_id": f"chain:{uuid4()}",
            "major_card_id": f"card:{uuid4()}",
            "card_created_event": _FakeEvent({"event_type": "news.card_created"}),
            "chain_started_event": _FakeEvent({"event_type": "news.chain_started"}),
            "t0_at": datetime.now(timezone.utc),
        }

    async def _fake_broadcast_many(*args, **kwargs):
        return None

    _patch_market_services(monkeypatch, chain_starter=_fake_start_chain)
    monkeypatch.setattr(api_module.hub, "broadcast_many", _fake_broadcast_many)

    # The binding kind comes from the server quote (WORLD_EVENT), not from the
    # client; the 9000 request price is only a budget, the charge is 2000.
    resp = client.post(
        "/news/store/purchase",
        json={
            "buyer_user_id": buyer,
            "kind": "RUMOR",
            "price_cash": 9000.0,
            "symbols": ["ABC"],
            "initial_text": "auto chain bind",
            "accept_auto_chain": True,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["chain_id"] and body["chain_id"].startswith("chain:")
    assert calls, "expected start_chain to be called"
    assert calls[0]["kind"] == "WORLD_EVENT"
    assert calls[0]["t0_seconds"] == 45
    assert calls[0]["seed"] == 11
    assert abs(float(get_snapshot(buyer).cash) - 198000.0) < 1e-6
