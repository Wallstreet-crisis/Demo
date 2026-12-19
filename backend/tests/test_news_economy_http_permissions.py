"""M3 HTTP boundary: real tokens/actors, owner scoping, redaction, old routes."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest

from news_economy_support import (
    DEFAULT_NOW,
    cash,
    count_rows,
    create_root_news,
    deliver,
    economy_env,  # noqa: F401
    send_due,
    set_economy_env,
)
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.ledger import create_account
from ifrontier.services import news_promotion


def at(seconds: float):
    return DEFAULT_NOW + timedelta(seconds=float(seconds))


def _make_players(names):
    for name in names:
        create_account(name, owner_type="user", initial_cash=1000.0)
        news_db.create_user(name)


def _force(monkeypatch, *, price="5", first=6, interval=12, batches=2, fee_ratio=None):
    set_economy_env(
        monkeypatch,
        price=price,
        first_min=first,
        first_max=first,
        interval_min=interval,
        interval_max=interval,
        batches=batches,
        fee_ratio=fee_ratio,
    )


def test_http_promotion_tokens_actor_ownership_idempotency_and_redaction(economy_env, monkeypatch):
    env = economy_env
    _make_players(["user:p1", "user:p2"])
    _force(monkeypatch, price="5", first=6, interval=12, batches=2, fee_ratio="0.25")
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-HTTP")
    quote_body = {"variant_id": root_id, "recipient_ids": ["user:p1", "user:p2"]}

    # No token / bad token / mismatched body actor are rejected before business.
    no_token = env.client.post("/news/economy/promotions/quote", json=quote_body, headers={"X-Room-Id": env.room})
    assert no_token.status_code == 401
    bad_token = env.client.post(
        "/news/economy/promotions/quote",
        json=quote_body,
        headers={"X-Room-Id": env.room, "X-Player-Token": "not-a-token"},
    )
    assert bad_token.status_code == 401
    mismatch = env.client.post(
        "/news/economy/promotions/quote",
        json={**quote_body, "from_actor_id": "user:bob"},
        headers=env.auth("user:alice"),
    )
    assert mismatch.status_code == 403
    assert cash("user:alice") == 100000.0
    assert count_rows("SELECT COUNT(*) FROM news_economy_quotes") == 0

    # Token-derived actor (body actor omitted) can quote; response is redacted.
    quoted = env.client.post(
        "/news/economy/promotions/quote",
        json=quote_body,
        headers=env.auth("user:alice", key=f"q-{uuid4()}"),
    )
    assert quoted.status_code == 200, quoted.text
    qb = quoted.json()
    assert qb["reserved_cents"] == 1000 and qb["recipient_count"] == 2
    assert qb["actor_id"] == "user:alice" and qb["depth_surcharge"] is False
    assert "user:p1" not in quoted.text and "recipient_ids" not in qb
    quote_id = qb["quote_id"]

    # Accept binds the quote and uses the token actor, not a body actor.
    accept_body = {
        "variant_id": root_id,
        "recipient_ids": ["user:p1", "user:p2"],
        "quote_id": quote_id,
    }
    key = "http-promo-key"
    accepted = env.client.post(
        "/news/economy/promotions", json=accept_body, headers=env.auth("user:alice", key=key)
    )
    assert accepted.status_code == 200, accepted.text
    ab = accepted.json()
    promo_id = ab["promotion_id"]
    assert ab["replayed"] is False and ab["reserved_cents"] == 1000
    assert "user:p1" not in accepted.text and "recipient_ids" not in ab
    assert cash("user:alice") == pytest.approx(100000.0 - 10.0)

    # Same key+payload replays identically without a second reservation.
    replay = env.client.post(
        "/news/economy/promotions", json=accept_body, headers=env.auth("user:alice", key=key)
    )
    assert replay.status_code == 200, replay.text
    assert replay.headers.get("idempotent-replayed") == "true"
    assert replay.json()["promotion_id"] == promo_id
    assert replay.json()["replayed"] is True
    assert cash("user:alice") == 100000.0 - 10.0
    assert count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 1
    assert count_rows("SELECT COUNT(*) FROM news_economy_requests") == 1
    # Same key with a different payload is a conflict, not a second purchase.
    conflict = env.client.post(
        "/news/economy/promotions",
        json={**accept_body, "recipient_ids": ["user:p1"]},
        headers=env.auth("user:alice", key=key),
    )
    assert conflict.status_code == 409, conflict.text
    assert cash("user:alice") == 100000.0 - 10.0
    assert count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 1

    # Owner-only status; another player gets a generic 404, never the record.
    own = env.client.get(f"/news/economy/promotions/{promo_id}", headers=env.auth("user:alice"))
    assert own.status_code == 200, own.text
    assert own.json()["promotion_id"] == promo_id
    assert "user:p1" not in own.text and "batch-0" not in own.text
    other = env.client.get(f"/news/economy/promotions/{promo_id}", headers=env.auth("user:bob"))
    assert other.status_code == 404
    assert promo_id not in other.text and root_id not in other.text
    anon = env.client.get(f"/news/economy/promotions/{promo_id}", headers={"X-Room-Id": env.room})
    assert anon.status_code == 401
    wrong_query = env.client.get(
        f"/news/economy/promotions/{promo_id}?player_id=user:bob", headers=env.auth("user:alice")
    )
    assert wrong_query.status_code == 403
    own_query = env.client.get(
        f"/news/economy/promotions/{promo_id}?player_id=user:alice", headers=env.auth("user:alice")
    )
    assert own_query.status_code == 200

    # A request with body actor supplied and matching the token is accepted.
    matched = env.client.post(
        "/news/economy/promotions/quote",
        json={**quote_body, "from_actor_id": "user:alice", "actor_id": "user:alice"},
        headers=env.auth("user:alice"),
    )
    assert matched.status_code == 200, matched.text

    # Advance the room clock and send batch 1 through the service handler; the
    # HTTP status reflects the real delivery/settlement without leaking names.
    sent = send_due(env, at(6))
    assert sent["processed"] == 1 and sent["sent_count"] == 1
    after_send = env.client.get(f"/news/economy/promotions/{promo_id}", headers=env.auth("user:alice"))
    body = after_send.json()
    assert body["status"] == "ACTIVE"
    assert body["batches"][0]["status"] == "DONE" and body["batches"][0]["sent_count"] == 1
    assert body["batches"][0]["delivery_cost_cents"] == 500
    assert "user:p1" not in after_send.text
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 1

    # Exact-version suppression via HTTP: real Bob token; body actor mismatch
    # is rejected; owner audit redacts counterparties/promoters/recipients.
    deliver(svc, root_id, "user:bob", sender="user:alice")
    supp_body = {
        "target_variant_id": root_id,
        "scope": "VERSION",
        "budget_cash": 10.0,
        "ttl_seconds": 60,
    }
    supp_quote = env.client.post(
        "/news/economy/suppressions/quote", json=supp_body, headers=env.auth("user:bob")
    )
    assert supp_quote.status_code == 200, supp_quote.text
    sq = supp_quote.json()
    assert sq["reserved_cents"] == 1000 and sq["max_blocks"] == 2
    assert "user:bob" in supp_quote.text  # buyer id is the caller; no counterparties
    assert "user:alice" not in supp_quote.text
    wrong_buyer = env.client.post(
        "/news/economy/suppressions/quote",
        json={**supp_body, "buyer_id": "user:alice"},
        headers=env.auth("user:bob"),
    )
    assert wrong_buyer.status_code == 403
    supp = env.client.post(
        "/news/economy/suppressions",
        json={**supp_body, "quote_id": sq["quote_id"]},
        headers=env.auth("user:bob", key="http-supp-key"),
    )
    assert supp.status_code == 200, supp.text
    sb = supp.json()
    supp_id = sb["suppression_id"]
    assert sb["reserved_cents"] == 1000 and sb["spent_cents"] == 0
    assert cash("user:bob") == 100000.0 - 10.0
    assert "user:alice" not in supp.text and root_id in supp.text  # buyer supplied exact target
    supp_replay = env.client.post(
        "/news/economy/suppressions",
        json={**supp_body, "quote_id": sq["quote_id"]},
        headers=env.auth("user:bob", key="http-supp-key"),
    )
    assert supp_replay.status_code == 200
    assert supp_replay.headers.get("idempotent-replayed") == "true"
    assert supp_replay.json()["suppression_id"] == supp_id
    assert cash("user:bob") == 100000.0 - 10.0
    own_supp = env.client.get(f"/news/economy/suppressions/{supp_id}", headers=env.auth("user:bob"))
    assert own_supp.status_code == 200
    assert "user:p1" not in own_supp.text and "user:alice" not in own_supp.text
    other_supp = env.client.get(f"/news/economy/suppressions/{supp_id}", headers=env.auth("user:alice"))
    assert other_supp.status_code == 404 and supp_id not in other_supp.text

    # The new router has no legacy operator/admin route; player tokens cannot
    # reach old /news/suppress or /news/propagate through this app (Lead mounts
    # old routes only in the legacy app, where they remain operator-guarded).
    route_paths = {getattr(r, "path", "") for r in __import__("ifrontier.app.news_economy_api", fromlist=["router"]).router.routes}
    assert not any(p.startswith("/news/suppress") or p.startswith("/news/propagate") for p in route_paths)
    for path in ("/news/suppress", "/news/propagate"):
        anon_old = env.client.post(path, json={}, headers={"X-Room-Id": env.room})
        assert anon_old.status_code == 401
        player_old = env.client.post(path, json={}, headers=env.auth("user:alice"))
        assert player_old.status_code in (403, 404)


def test_http_quote_expiry_staleness_and_budget_refusals(economy_env, monkeypatch):
    env = economy_env
    _make_players(["user:p1", "user:p2"])
    _force(monkeypatch, price="5", first=6, interval=12, batches=1, fee_ratio="0.25")
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-HTTP-QUOTE")
    deliver(svc, root_id, "user:bob", sender="user:alice")

    # Promotion quote is bound to the current pricing snapshot and expiry.
    q = env.client.post(
        "/news/economy/promotions/quote",
        json={"variant_id": root_id, "recipient_ids": ["user:p1"]},
        headers=env.auth("user:alice"),
    ).json()
    set_economy_env(monkeypatch, price="10")
    stale = env.client.post(
        "/news/economy/promotions",
        json={"variant_id": root_id, "recipient_ids": ["user:p1"], "quote_id": q["quote_id"]},
        headers=env.auth("user:alice", key="stale-promo"),
    )
    assert stale.status_code == 409, stale.text
    assert "pricing configuration changed" in stale.json()["detail"]
    assert cash("user:alice") == 100000.0
    assert count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 0
    # A fresh quote at 10 works and reserves 10, not 5.
    q2 = env.client.post(
        "/news/economy/promotions/quote",
        json={"variant_id": root_id, "recipient_ids": ["user:p1"]},
        headers=env.auth("user:alice"),
    ).json()
    assert q2["price_per_delivery_cents"] == 1000
    stale_accept_body = {"variant_id": root_id, "recipient_ids": ["user:p1"], "quote_id": q2["quote_id"]}
    over_budget = env.client.post(
        "/news/economy/promotions",
        json={**stale_accept_body, "max_spend_cash": 1.0},
        headers=env.auth("user:alice", key="over-budget"),
    )
    assert over_budget.status_code == 400, over_budget.text
    assert cash("user:alice") == 100000.0
    assert count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 0
    # Advance beyond the quote TTL (default 60s): the quote expires cleanly.
    env.set_now(at(61))
    expired = env.client.post(
        "/news/economy/promotions",
        json=stale_accept_body,
        headers=env.auth("user:alice", key="expired-promo"),
    )
    assert expired.status_code == 409, expired.text
    assert "quote expired" in expired.json()["detail"]
    assert cash("user:alice") == 100000.0
    # Fresh quote + accept at t+61 works at current 10 price.
    q3 = env.client.post(
        "/news/economy/promotions/quote",
        json={"variant_id": root_id, "recipient_ids": ["user:p1"]},
        headers=env.auth("user:alice"),
    ).json()
    ok = env.client.post(
        "/news/economy/promotions",
        json={"variant_id": root_id, "recipient_ids": ["user:p1"], "quote_id": q3["quote_id"]},
        headers=env.auth("user:alice", key="fresh-promo"),
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["reserved_cents"] == 1000
    assert cash("user:alice") == 99990.0

    # Suppression quote is also bound to price/expiry; stale quote has no cash
    # effect and no suppression row.
    sq = env.client.post(
        "/news/economy/suppressions/quote",
        json={"target_variant_id": root_id, "scope": "VERSION", "budget_cash": 10.0, "ttl_seconds": 60},
        headers=env.auth("user:bob"),
    ).json()
    set_economy_env(monkeypatch, price="3")
    stale_s = env.client.post(
        "/news/economy/suppressions",
        json={"target_variant_id": root_id, "scope": "VERSION", "budget_cash": 10.0, "ttl_seconds": 60, "quote_id": sq["quote_id"]},
        headers=env.auth("user:bob", key="stale-supp"),
    )
    assert stale_s.status_code == 409, stale_s.text
    assert "pricing configuration changed" in stale_s.json()["detail"]
    assert cash("user:bob") == 100000.0
    assert count_rows("SELECT COUNT(*) FROM news_economy_suppressions") == 0
    # A fresh suppression at the current unit price works.
    fresh_q = env.client.post(
        "/news/economy/suppressions/quote",
        json={"target_variant_id": root_id, "scope": "VERSION", "budget_cash": 10.0, "ttl_seconds": 60},
        headers=env.auth("user:bob"),
    ).json()
    assert fresh_q["unit_price_cents"] == 300 and fresh_q["max_blocks"] == 3
    fresh = env.client.post(
        "/news/economy/suppressions",
        json={"target_variant_id": root_id, "scope": "VERSION", "budget_cash": 10.0, "ttl_seconds": 60, "quote_id": fresh_q["quote_id"]},
        headers=env.auth("user:bob", key="fresh-supp"),
    )
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["reserved_cents"] == 1000 and cash("user:bob") == 99990.0
    # Expired suppression quote has no side effects.
    sq2 = env.client.post(
        "/news/economy/suppressions/quote",
        json={"target_variant_id": root_id, "scope": "VERSION", "budget_cash": 5.0, "ttl_seconds": 60},
        headers=env.auth("user:bob"),
    ).json()
    env.set_now(at(200))
    expired_s = env.client.post(
        "/news/economy/suppressions",
        json={"target_variant_id": root_id, "scope": "VERSION", "budget_cash": 5.0, "ttl_seconds": 60, "quote_id": sq2["quote_id"]},
        headers=env.auth("user:bob", key="expired-supp"),
    )
    assert expired_s.status_code == 409, expired_s.text
    assert cash("user:bob") == 99990.0
    assert count_rows("SELECT COUNT(*) FROM news_economy_suppressions") == 1
