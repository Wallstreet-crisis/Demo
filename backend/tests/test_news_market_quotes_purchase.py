"""P1.4 server-side black-market quotes, purchase, idempotency and concurrency.

All tests use the isolated room harness in ``news_market_test_support`` (real
SQLite room, real ledger/event store, real HTTP auth + idempotency, no default
database).  They lock the rules that the old ``/news/store/purchase`` path
violated: the server owns the price and content, an offer/shelf item identity
is required, stale/repriced/expired quotes never transact at the old price,
and concurrent buyers cannot oversell a single instance.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from news_market_test_support import BASE_NOW, MarketEnv, market_env, news_db  # noqa: F401
from ifrontier.infra.sqlite import db, news as news_db_module
from ifrontier.services.news import NewsService


def _count(sql: str, params: tuple = ()) -> int:
    row = db.get_connection().execute(sql, params).fetchone()
    return int(row[0]) if row is not None else 0


def _room_items() -> list[dict]:
    return [
        {
            "kind": "RUMOR",
            "price_cash": 1111.0,
            "description": "alpha server content",
            "requires_symbols": False,
            "trigger_mode": "IMMEDIATE",
            "tags": ["alpha"],
            "rarity": "COMMON",
            "enabled": True,
        },
        {
            "kind": "RUMOR",
            "price_cash": 2222.0,
            "description": "beta server content",
            "requires_symbols": False,
            "trigger_mode": "IMMEDIATE",
            "tags": ["beta"],
            "rarity": "RARE",
            "enabled": True,
        },
    ]


def _catalog_map(env: MarketEnv, actor: str = "alice") -> dict[str, dict]:
    resp = env.get("/news/market/catalog", actor=actor)
    assert resp.status_code == 200, resp.text
    return {item["description"]: item for item in resp.json()["items"]}


def test_catalog_items_have_identity_and_purchase_uses_server_price_and_content(market_env: MarketEnv) -> None:
    env = market_env
    env.set_room_store_items(_room_items())
    items = _catalog_map(env)
    assert set(items) == {"alpha server content", "beta server content"}
    alpha, beta = items["alpha server content"], items["beta server content"]

    # Same kind, different price/content -> distinct item identity and quote.
    assert alpha["kind"] == beta["kind"] == "RUMOR"
    assert alpha["offer_id"] != beta["offer_id"]
    assert alpha["shelf_item_id"] != beta["shelf_item_id"]
    assert alpha["price_cash"] == pytest.approx(1111.0)
    assert beta["price_cash"] == pytest.approx(2222.0)
    assert alpha["content_hash"] != beta["content_hash"]
    for offer in (alpha, beta):
        assert offer["delivery_mode"] == "IMMEDIATE"
        assert offer["price_version"] == 1
        assert offer["valid_until"]
        assert offer["stock_remaining"] == 1
        assert offer["buyer_scope"]["mode"] == "USER"
        assert offer["buyer_scope"]["user_id"] == env.actors["alice"]
        assert offer["rights"]["hold"] is True
        assert offer["rights"]["resale"] is True
        assert offer["rights"]["cite"] is True
        assert offer["rights"]["verify"] is True
        assert offer["rights"]["disclose"] is False
        assert offer["rights"]["intervene"] is False
        assert offer["effects"]["delivery"] == "VARIANT_ON_PURCHASE"
        assert offer["effects"]["declared"] is True

    # A client-supplied text override is refused; no money moves.
    resp = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"override-{uuid4()}",
        body={
            "offer_id": alpha["offer_id"],
            "price_cash": 1.0,
            "initial_text": "HACKED CLIENT TEXT",
            "symbols": ["BLUEGOLD"],
        },
    )
    assert resp.status_code == 400, resp.text
    assert env.cash("alice") == pytest.approx(100_000.0)
    assert _count("SELECT COUNT(*) FROM news") == 0

    # Old price_cash is only a maximum budget: the server price is charged and
    # the delivered text/tags/rarity belong to the chosen item, not the request.
    resp = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"buy-alpha-{uuid4()}",
        body={
            "offer_id": alpha["offer_id"],
            "price_cash": 999_999.0,
            "expected_price_cash": 1111.0,
            "symbols": ["BLUEGOLD"],
        },
    )
    assert resp.status_code == 200, resp.text
    bought_alpha = resp.json()
    assert bought_alpha["offer_id"] == alpha["offer_id"]
    assert bought_alpha["shelf_item_id"] == alpha["shelf_item_id"]
    assert bought_alpha["price_cash"] == pytest.approx(1111.0)
    assert bought_alpha["charged_cash"] == pytest.approx(1111.0)
    assert bought_alpha["kind"] == "RUMOR"
    assert bought_alpha["buyer_user_id"] == env.actors["alice"]
    assert bought_alpha["instance_id"]
    assert bought_alpha["receipt_id"]
    assert bought_alpha["status"] == "ACTIVE"
    assert bought_alpha["delivery"]["delivered"] is True
    assert env.cash("alice") == pytest.approx(100_000.0 - 1111.0)

    card = news_db.get_main_card(bought_alpha["card_id"])
    assert card is not None
    assert card.tags == ["alpha"]
    assert card.rarity == "COMMON"
    inbox = news_db.list_inbox(user_id=env.actors["alice"], limit=50)
    alpha_texts = [it["text"] for it in inbox if it["variant_id"] == bought_alpha["variant_id"]]
    assert alpha_texts == ["alpha server content"]

    # Budget below the beta server price is refused before any side effect.
    resp = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"budget-{uuid4()}",
        body={"offer_id": beta["offer_id"], "price_cash": 1111.0, "symbols": ["BLUEGOLD"]},
    )
    assert resp.status_code == 409, resp.text
    assert "PRICE_ABOVE_BUDGET" in resp.json()["detail"]
    assert env.cash("alice") == pytest.approx(100_000.0 - 1111.0)

    # Stale expected price is refused even though the budget would cover it.
    resp = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"stale-{uuid4()}",
        body={
            "offer_id": beta["offer_id"],
            "max_price_cash": 9999.0,
            "expected_price_cash": 1111.0,
            "symbols": ["BLUEGOLD"],
        },
    )
    assert resp.status_code == 409, resp.text
    assert "PRICE_CHANGED" in resp.json()["detail"]
    assert env.cash("alice") == pytest.approx(100_000.0 - 1111.0)

    # Correct quote for the beta item delivers beta's text/rarity at beta's price.
    resp = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"buy-beta-{uuid4()}",
        body={
            "offer_id": beta["offer_id"],
            "max_price_cash": 3000.0,
            "expected_price_cash": 2222.0,
            "symbols": ["BLUEGOLD"],
        },
    )
    assert resp.status_code == 200, resp.text
    bought_beta = resp.json()
    assert bought_beta["card_id"] != bought_alpha["card_id"]
    assert bought_beta["price_cash"] == pytest.approx(2222.0)
    assert env.cash("alice") == pytest.approx(100_000.0 - 1111.0 - 2222.0)
    card_beta = news_db.get_main_card(bought_beta["card_id"])
    assert card_beta is not None and card_beta.tags == ["beta"] and card_beta.rarity == "RARE"
    inbox = news_db.list_inbox(user_id=env.actors["alice"], limit=50)
    assert [it["text"] for it in inbox if it["variant_id"] == bought_beta["variant_id"]] == [
        "beta server content"
    ]

    # Two purchases -> two independent holdings; ownership/ledger/delivery all present.
    assert _count("SELECT COUNT(*) FROM news WHERE variant_id IS NULL") == 2
    assert _count("SELECT COUNT(*) FROM news_deliveries WHERE to_player_id = ?", (env.actors["alice"],)) == 2
    assert _count("SELECT COUNT(*) FROM news_ownership WHERE user_id = ?", (env.actors["alice"],)) == 2
    assert _count("SELECT COUNT(*) FROM ledger_entries WHERE account_id = ?", (env.actors["alice"],)) == 2

    # Buyer scope: bob cannot see or buy alice's private quotes.
    bob_items = env.get("/news/market/catalog", actor="bob")
    assert bob_items.status_code == 200, bob_items.text
    bob_offer_ids = {it["offer_id"] for it in bob_items.json()["items"]}
    assert alpha["offer_id"] not in bob_offer_ids
    assert beta["offer_id"] not in bob_offer_ids
    stolen = env.post(
        "/news/market/purchase",
        actor="bob",
        key=f"steal-{uuid4()}",
        body={"offer_id": alpha["offer_id"], "symbols": ["BLUEGOLD"]},
    )
    assert stolen.status_code == 404, stolen.text
    assert env.cash("bob") == pytest.approx(100_000.0)


def test_reprice_supersedes_old_quote_and_old_price_never_transacts(market_env: MarketEnv) -> None:
    env = market_env
    env.set_room_store_items(_room_items()[:1])
    first = _catalog_map(env)["alpha server content"]
    old_offer_id = first["offer_id"]

    reprice = env.post(
        f"/studio/news/market/offers/{old_offer_id}/reprice",
        admin=True,
        key=f"reprice-{uuid4()}",
        body={"new_price_cash": 1500.0},
    )
    assert reprice.status_code == 200, reprice.text
    new_offer = reprice.json()
    assert new_offer["offer_id"] != old_offer_id
    assert new_offer["shelf_item_id"] == first["shelf_item_id"]
    assert new_offer["price_cash"] == pytest.approx(1500.0)
    assert new_offer["price_version"] == 2
    assert new_offer["status"] == "OFFERED"

    # Old quote is superseded: using it cannot buy at the old price.
    old_attempt = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"old-{uuid4()}",
        body={"offer_id": old_offer_id, "max_price_cash": 9999.0, "expected_price_cash": 1111.0},
    )
    assert old_attempt.status_code == 409, old_attempt.text
    assert "OFFER_SUPERSEDED" in old_attempt.json()["detail"]
    assert env.cash("alice") == pytest.approx(100_000.0)

    # Catalog only exposes the new quote.
    after = _catalog_map(env)
    assert set(after) == {"alpha server content"}
    assert after["alpha server content"]["offer_id"] == new_offer["offer_id"]
    assert after["alpha server content"]["price_cash"] == pytest.approx(1500.0)

    # Old expected price against the new quote is refused.
    stale = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"stale2-{uuid4()}",
        body={
            "offer_id": new_offer["offer_id"],
            "max_price_cash": 9999.0,
            "expected_price_cash": 1111.0,
        },
    )
    assert stale.status_code == 409, stale.text
    assert "PRICE_CHANGED" in stale.json()["detail"]
    assert env.cash("alice") == pytest.approx(100_000.0)

    # Old price used as the budget cap is also refused.
    low_budget = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"low-{uuid4()}",
        body={"offer_id": new_offer["offer_id"], "price_cash": 1111.0},
    )
    assert low_budget.status_code == 409, low_budget.text
    assert "PRICE_ABOVE_BUDGET" in low_budget.json()["detail"]
    assert env.cash("alice") == pytest.approx(100_000.0)

    # Only accepting the repriced quote transacts, at the new server price.
    ok = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"new-{uuid4()}",
        body={
            "offer_id": new_offer["offer_id"],
            "expected_price_cash": 1500.0,
            "expected_price_version": 2,
            "max_price_cash": 1500.0,
        },
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["price_cash"] == pytest.approx(1500.0)
    assert body["price_version"] == 2
    assert env.cash("alice") == pytest.approx(98_500.0)
    assert _count("SELECT COUNT(*) FROM news") == 2


def test_expired_quote_is_refused_and_catalog_issues_fresh_quote(
    market_env: MarketEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = market_env
    env.set_room_store_items(_room_items()[:1])
    old = _catalog_map(env)["alpha server content"]
    assert old["valid_until"] > BASE_NOW

    # Move the economic clock past the quote validity.
    env.set_now(monkeypatch, env.base_now + timedelta(hours=2))
    expired = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"expired-{uuid4()}",
        body={"offer_id": old["offer_id"], "max_price_cash": 9999.0},
    )
    assert expired.status_code == 409, expired.text
    assert "OFFER_EXPIRED" in expired.json()["detail"]
    assert env.cash("alice") == pytest.approx(100_000.0)
    assert _count("SELECT COUNT(*) FROM news") == 0

    # A fresh catalog call replaces the expired quote; the old id stays dead.
    fresh = _catalog_map(env)["alpha server content"]
    assert fresh["offer_id"] != old["offer_id"]
    assert fresh["price_cash"] == pytest.approx(1111.0)
    assert datetime.fromisoformat(fresh["valid_until"]) > env.base_now + timedelta(hours=2)

    old_again = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"old-again-{uuid4()}",
        body={"offer_id": old["offer_id"], "max_price_cash": 9999.0},
    )
    assert old_again.status_code == 409, old_again.text
    assert env.cash("alice") == pytest.approx(100_000.0)

    ok = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"fresh-{uuid4()}",
        body={"offer_id": fresh["offer_id"], "expected_price_cash": 1111.0},
    )
    assert ok.status_code == 200, ok.text
    assert env.cash("alice") == pytest.approx(100_000.0 - 1111.0)


def test_concurrent_single_instance_public_offer_cannot_oversell(market_env: MarketEnv) -> None:
    env = market_env
    offer = env.create_offer(
        buyer_user_id=None,
        audience="PUBLIC",
        kind="RUMOR",
        price_cash=3000.0,
        stock_total=1,
        text_template="public single instance",
        description="public single instance",
    )
    offer_id = offer["offer_id"]
    barrier = threading.Barrier(2)
    results: list[tuple[int, dict]] = [None, None]  # type: ignore[list-item]

    def _worker(index: int, actor_name: str) -> None:
        client = env.client.__class__(env.app)
        try:
            barrier.wait(timeout=10)
            resp = client.post(
                "/news/market/purchase",
                headers=env.token_headers(env.actors[actor_name], key=f"race-{actor_name}-{uuid4()}"),
                json={"offer_id": offer_id, "symbols": ["BLUEGOLD"]},
            )
            results[index] = (resp.status_code, resp.json())
        finally:
            client.close()

    threads = [
        threading.Thread(target=_worker, args=(0, "alice")),
        threading.Thread(target=_worker, args=(1, "bob")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads)
    assert all(result is not None for result in results)

    statuses = sorted(result[0] for result in results)
    assert statuses == [200, 409], results
    loser = next(result for result in results if result[0] == 409)
    assert "SOLD_OUT" in loser[1]["detail"]

    winner_idx = next(i for i, result in enumerate(results) if result[0] == 200)
    winner = ("alice", "bob")[winner_idx]
    loser_name = ("bob", "alice")[winner_idx]
    assert env.cash(winner) == pytest.approx(97_000.0)
    assert env.cash(loser_name) == pytest.approx(100_000.0)

    # Exactly one charge, card, delivery, ownership and instance; stock is 0.
    assert _count("SELECT COUNT(*) FROM news WHERE variant_id IS NULL") == 1
    assert _count("SELECT COUNT(*) FROM news WHERE variant_id IS NOT NULL") == 1
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 1
    assert _count("SELECT COUNT(*) FROM news_ownership") == 1
    assert _count("SELECT COUNT(*) FROM ledger_entries WHERE asset_type = 'CASH'") == 1
    assert _count("SELECT COUNT(*) FROM news_inventory_instances") == 1
    row = db.get_connection().execute(
        "SELECT status, stock_remaining FROM news_market_offers WHERE offer_id = ?", (offer_id,)
    ).fetchone()
    assert row is not None and row["status"] == "SOLD_OUT" and row["stock_remaining"] == 0
    # Buyer total wealth moved by exactly the server price (no extra settlement).
    assert env.cash("alice") + env.cash("bob") == pytest.approx(200_000.0 - 3000.0)


def test_keyed_purchase_replays_after_reconnect_and_conflicts_on_changed_payload(
    market_env: MarketEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = market_env
    offer = env.create_offer(
        kind="RUMOR",
        price_cash=1500.0,
        stock_total=2,
        text_template="idempotent server content",
        description="idempotent server content",
    )
    key = f"buy-{uuid4()}"
    body = {"offer_id": offer["offer_id"], "max_price_cash": 1500.0, "symbols": ["BLUEGOLD"]}
    first = env.post("/news/market/purchase", actor="alice", key=key, body=body)
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert env.cash("alice") == pytest.approx(98_500.0)
    assert _count("SELECT COUNT(*) FROM news_inventory_instances") == 1
    assert _count("SELECT COUNT(*) FROM ledger_entries WHERE account_id = ?", (env.actors["alice"],)) == 1

    # Simulate a service/connection restart: the committed state is replayable.
    from ifrontier.infra.sqlite.db import close_room_connections

    close_room_connections(env.room)
    restarted = env.client.__class__(env.app)
    try:
        retry = restarted.post(
            "/news/market/purchase",
            headers=env.token_headers(env.actors["alice"], key=key),
            json=body,
        )
        assert retry.status_code == 200, retry.text
        assert retry.headers.get("Idempotent-Replayed") == "true"
        assert retry.json() == first_body
    finally:
        restarted.close()
    env.client = env.client  # keep reference for later calls
    assert env.cash("alice") == pytest.approx(98_500.0)
    assert _count("SELECT COUNT(*) FROM news_inventory_instances") == 1
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 1

    # Same key with a different payload conflicts without side effects.
    conflict = env.post(
        "/news/market/purchase",
        actor="alice",
        key=key,
        body={**body, "max_price_cash": 2000.0},
    )
    assert conflict.status_code == 409, conflict.text
    assert "IDEMPOTENCY_KEY_CONFLICT" in conflict.json()["detail"]
    assert env.cash("alice") == pytest.approx(98_500.0)
    assert _count("SELECT COUNT(*) FROM news_inventory_instances") == 1

    # A different key is a legitimate second purchase of the second stock unit.
    second = env.post(
        "/news/market/purchase",
        actor="alice",
        key=f"buy2-{uuid4()}",
        body=body,
    )
    assert second.status_code == 200, second.text
    assert second.json()["instance_id"] != first_body["instance_id"]
    assert env.cash("alice") == pytest.approx(97_000.0)
    assert _count("SELECT COUNT(*) FROM news_inventory_instances") == 2
    row = db.get_connection().execute(
        "SELECT status, stock_remaining FROM news_market_offers WHERE offer_id = ?", (offer["offer_id"],)
    ).fetchone()
    assert row is not None and row["stock_remaining"] == 0 and row["status"] == "SOLD_OUT"


def test_bankrupt_buyer_is_refused_before_any_charge_or_stock_move(market_env: MarketEnv) -> None:
    env = market_env
    env.add_actor("poor", cash=100.0)
    offer = env.create_offer(
        buyer_user_id=env.actors["poor"],
        kind="RUMOR",
        price_cash=1000.0,
        text_template="too expensive for bankrupt",
    )
    resp = env.post(
        "/news/market/purchase",
        actor="poor",
        key=f"poor-{uuid4()}",
        body={"offer_id": offer["offer_id"]},
    )
    assert resp.status_code == 403, resp.text
    assert "PLAYER_BANKRUPT" in resp.json()["detail"]
    assert env.cash("poor") == pytest.approx(100.0)
    assert _count("SELECT COUNT(*) FROM news") == 0
    row = db.get_connection().execute(
        "SELECT status, stock_remaining FROM news_market_offers WHERE offer_id = ?", (offer["offer_id"],)
    ).fetchone()
    assert row is not None and row["status"] == "OFFERED" and row["stock_remaining"] == 1


def test_failed_delivery_rolls_back_charge_stock_and_key_then_retry_succeeds(
    market_env: MarketEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = market_env
    offer = env.create_offer(
        kind="RUMOR",
        price_cash=1700.0,
        text_template="rollback server content",
    )
    original_deliver = NewsService.deliver_variant
    calls = {"n": 0}

    def _flaky_deliver(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("simulated delivery outage")
        return original_deliver(self, *args, **kwargs)

    monkeypatch.setattr(NewsService, "deliver_variant", _flaky_deliver)
    key = f"rollback-{uuid4()}"
    body = {"offer_id": offer["offer_id"], "max_price_cash": 1700.0}
    failed = env.post("/news/market/purchase", actor="alice", key=key, body=body)
    assert failed.status_code == 400, failed.text
    assert "simulated delivery outage" in failed.json()["detail"]

    # Charge, card, variant, delivery, ownership, inventory and stock all rolled back.
    assert env.cash("alice") == pytest.approx(100_000.0)
    assert _count("SELECT COUNT(*) FROM news") == 0
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 0
    assert _count("SELECT COUNT(*) FROM news_ownership") == 0
    assert _count("SELECT COUNT(*) FROM ledger_entries") == 0
    assert _count("SELECT COUNT(*) FROM news_inventory_instances") == 0
    from ifrontier.infra.sqlite import idempotency as idem

    assert idem.get_record(
        actor=env.actors["alice"], endpoint="POST /news/market/purchase", request_key=key
    ) is None
    row = db.get_connection().execute(
        "SELECT status, stock_remaining FROM news_market_offers WHERE offer_id = ?", (offer["offer_id"],)
    ).fetchone()
    assert row is not None and row["status"] == "OFFERED" and row["stock_remaining"] == 1

    # Same key can be retried and now commits exactly once.
    retry = env.post("/news/market/purchase", actor="alice", key=key, body=body)
    assert retry.status_code == 200, retry.text
    assert retry.headers.get("Idempotent-Replayed") is None
    assert env.cash("alice") == pytest.approx(100_000.0 - 1700.0)
    assert _count("SELECT COUNT(*) FROM news") == 2
    assert _count("SELECT COUNT(*) FROM news_deliveries") == 1
    assert _count("SELECT COUNT(*) FROM news_inventory_instances") == 1
    assert _count("SELECT COUNT(*) FROM ledger_entries WHERE account_id = ?", (env.actors["alice"],)) == 1
    assert calls["n"] == 2
