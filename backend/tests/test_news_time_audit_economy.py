"""Independent M3 adversarial audit: replay/concurrency/refund conservation.

These tests deliberately attack the money paths rather than repeat the happy
path: two concurrent accepts with the same idempotency key must reserve once;
suppression expiry refunds once across lazy reads and the release handler; and
suppression never removes a copy that was already delivered.  The mode is
explicitly ``timed`` (production default) and asserted.
"""

from __future__ import annotations

import threading
from datetime import timedelta
from uuid import uuid4

import pytest

from news_economy_support import (
    balance_summary,
    cash,
    count_rows,
    create_root_news,
    deliver,
    economy_env as economy_env_fixture,
)
from news_time_legacy import assert_timing_mode, pin_timed

from ifrontier.infra.sqlite.db import room_id_var
from ifrontier.services import news_promotion, news_suppression


@pytest.fixture
def economy_env(request, monkeypatch):
    # The shared support fixture builds services/routes; pin and verify timed
    # before it does so.
    pin_timed(monkeypatch)
    assert_timing_mode("timed")
    env = request.getfixturevalue("economy_env_fixture")
    yield env


def _conserve_from(summary: dict) -> None:
    # player cash + escrow + revenue is the entire closed system movement.
    total = float(summary["total"])
    accounted = (
        float(summary["player_cash"])
        + float(summary["escrow"])
        + float(summary["revenue"])
    )
    assert accounted == pytest.approx(total, abs=0.02), summary
    reconcile = summary["reconcile"]
    if isinstance(reconcile, dict):
        # reconcile output is informative; any explicit mismatch must be loud.
        assert not reconcile.get("errors"), reconcile
        assert not reconcile.get("mismatches"), reconcile


def test_concurrent_replayed_promotion_accepts_charge_once_and_conserve_cash(economy_env):
    env = economy_env
    svc = env.service()
    card_id, root = create_root_news(
        svc, owner="user:alice", text="ECONOMY-AUDIT-ROOT", deliver_to=()
    )
    before = balance_summary()
    cash_before = cash("user:alice")
    now = env.now()
    quote = news_promotion.quote_promotion(
        root,
        "user:alice",
        recipient_ids=["user:bob", "user:carol"],
        now=now,
    )
    request_key = f"audit-concurrent-promo-{uuid4()}"
    barrier = threading.Barrier(2)
    results = [None, None]
    errors: list[BaseException | None] = [None, None]

    def worker(index: int) -> None:
        token = room_id_var.set(env.room)
        try:
            barrier.wait(timeout=10)
            results[index] = news_promotion.accept_promotion(
                root,
                "user:alice",
                recipient_ids=["user:bob", "user:carol"],
                quote_id=quote["quote_id"],
                request_key=request_key,
                now=now,
            )
        except BaseException as exc:  # pragma: no cover - recorded below
            errors[index] = exc
        finally:
            room_id_var.reset(token)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not any(thread.is_alive() for thread in threads), "concurrent accept hung"

    successes = [r for r in results if isinstance(r, dict)]
    assert successes, f"both concurrent accepts failed: {errors}"
    # At most one promotion row; the same idempotency key never reserves twice.
    assert count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 1
    assert count_rows("SELECT COUNT(*) FROM news_economy_requests") == 1
    assert cash("user:alice") == pytest.approx(cash_before - 10.0)
    mid = balance_summary()
    assert mid["escrow"] == pytest.approx(10.0)
    _conserve_from(mid)

    # Sequential retry after the concurrent burst replays without new effects.
    retry = news_promotion.accept_promotion(
        root,
        "user:alice",
        recipient_ids=["user:bob", "user:carol"],
        quote_id=quote["quote_id"],
        request_key=request_key,
        now=now,
    )
    assert retry.get("replayed") is True
    assert count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 1
    assert cash("user:alice") == pytest.approx(cash_before - 10.0)
    _conserve_from(balance_summary())

    # A different payload under the same key is a conflict, never a second buy.
    with pytest.raises(Exception) as excinfo:
        news_promotion.accept_promotion(
            root,
            "user:alice",
            recipient_ids=["user:bob", "user:carol", "user:dave"],
            request_key=request_key,
            now=now,
        )
    assert "idempotency" in str(excinfo.value).lower() or "conflict" in str(excinfo.value).lower()
    assert count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 1
    assert cash("user:alice") == pytest.approx(cash_before - 10.0)
    assert root and card_id


def test_suppression_expiry_refunds_once_and_never_removes_delivered_copies(economy_env):
    env = economy_env
    svc = env.service()
    card_id, root = create_root_news(
        svc, owner="user:alice", text="ECONOMY-SUPPRESS-ROOT", deliver_to=()
    )
    # A copy already delivered before the suppression is accepted must remain.
    deliver(svc, root, "user:bob", sender="user:alice", reason="SYSTEM_GRANT")
    delivered_before = count_rows(
        "SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'user:bob'",
        (root,),
    )
    assert delivered_before == 1

    before_cash = cash("user:alice")
    before = balance_summary()
    quote = news_suppression.quote_suppression(
        "user:alice",
        scope="SOURCE",
        target_variant_id=root,
        budget_cash=10.0,
        ttl_seconds=5,
        now=env.now(),
    )
    accepted = news_suppression.accept_suppression(
        "user:alice",
        scope="SOURCE",
        target_variant_id=root,
        budget_cash=10.0,
        ttl_seconds=5,
        quote_id=quote["quote_id"],
        request_key=f"audit-suppress-{uuid4()}",
        now=env.now(),
    )
    suppression_id = accepted["suppression_id"]
    assert cash("user:alice") == pytest.approx(before_cash - 10.0)
    mid = balance_summary()
    assert mid["escrow"] == pytest.approx(10.0)
    _conserve_from(mid)
    # The already-delivered copy is not deleted/rolled back by suppression.
    assert count_rows(
        "SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'user:bob'",
        (root,),
    ) == delivered_before

    # Expire the budget; lazy owner read and the explicit release handler race
    # to refund, but exactly 10.0 is returned once.
    env.set_now(env.now() + timedelta(seconds=30))
    released_first = news_suppression.get_suppression(
        suppression_id, actor_id="user:alice", now=env.now()
    )
    assert released_first["status"] in {"EXPIRED", "RELEASED"}
    after_read = balance_summary()
    assert cash("user:alice") == pytest.approx(before_cash)
    assert after_read["escrow"] == pytest.approx(0.0)
    _conserve_from(after_read)

    # Repeated explicit release/reconcile must not double refund.
    news_suppression.release_expired(now=env.now())
    news_suppression.release_expired(now=env.now())
    again = news_suppression.get_suppression(
        suppression_id, actor_id="user:alice", now=env.now()
    )
    assert again["status"] in {"EXPIRED", "RELEASED"}
    assert cash("user:alice") == pytest.approx(before_cash)
    final = balance_summary()
    assert final["escrow"] == pytest.approx(0.0)
    _conserve_from(final)
    assert count_rows(
        "SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'user:bob'",
        (root,),
    ) == delivered_before
    # The pre-existing delivered copy is still readable in Bob's own view.
    # (Receipt rows are not exposed by this test's direct DB assertion beyond
    # the delivery count; no rollback path touched it.)
    assert root and card_id
