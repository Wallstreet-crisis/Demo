"""M3 suppression: exact/source budgets, 25%/100% channel fees, cutoff, natural hook."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest

from news_economy_support import (
    DEFAULT_NOW,
    balance_summary,
    cash,
    count_rows,
    create_root_news,
    deliver,
    economy_env,  # noqa: F401
    send_due,
    set_economy_env,
)
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_economy as econ_db
from ifrontier.infra.sqlite.ledger import create_account
from ifrontier.infra.sqlite.news_economy import NewsEconomyError
from ifrontier.services import news_promotion, news_suppression


def at(seconds: float):
    return DEFAULT_NOW + timedelta(seconds=float(seconds))


def _make_players(names=("user:p1", "user:p2", "user:p3", "user:p4", "user:p5", "user:p6"), cash_value=1000.0):
    for name in names:
        create_account(name, owner_type="user", initial_cash=cash_value)
        news_db.create_user(name)


def _force(monkeypatch, *, price="5", first=6, interval=12, batches=3, fee_ratio=None):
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


def _promo(env, root_id, recipients, *, now, key=None):
    return news_promotion.accept_promotion(
        root_id,
        "user:alice",
        recipient_ids=list(recipients),
        request_key=key or f"promo-{uuid4()}",
        now=now,
    )


@pytest.mark.parametrize(
    "ratio, expected",
    [
        (
            "0.25",
            {
                "channel_fee_cents": 200,
                "refunded_cents": 600,
                "outlay_cents": 1800,
                "alice_cash": 100000.0 - 18.0,
                "revenue_cents": 2600,
            },
        ),
        (
            "1.0",
            {
                "channel_fee_cents": 800,
                "refunded_cents": 0,
                "outlay_cents": 2400,
                "alice_cash": 100000.0 - 24.0,
                "revenue_cents": 3200,
            },
        ),
    ],
)
def test_blocked_promo_channel_fee_25_vs_100_and_settlement(economy_env, monkeypatch, ratio, expected):
    env = economy_env
    _make_players()
    initial_total = balance_summary()["total"]
    _force(monkeypatch, price="4", first=6, interval=12, batches=3, fee_ratio=ratio)
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-SUPPRESS")
    deliver(svc, root_id, "user:bob", sender="user:alice")  # Bob may read the exact version.
    recipients = ["user:p1", "user:p2", "user:p3", "user:p4", "user:p5", "user:p6"]
    promo = _promo(env, root_id, recipients, now=at(0))
    promo_id = promo["promotion_id"]
    assert promo["reserved_cents"] == 2400
    assert cash("user:alice") == pytest.approx(100000.0 - 24.0)

    # Batch 1 sends (suppression does not exist yet).
    b1 = send_due(env, at(6))
    assert b1["processed"] == 1 and b1["sent_count"] == 2
    assert cash("user:alice") == pytest.approx(100000.0 - 24.0)

    # Bob buys exact-version suppression after batch 1's cutoff (t+6) and
    # before batch 2's cutoff (t+18): two blocked opportunities at 4 cash each.
    supp = news_suppression.accept_suppression(
        "user:bob",
        target_variant_id=root_id,
        scope="VERSION",
        budget_cash=8.0,
        ttl_seconds=60,
        now=at(7),
    )
    supp_id = supp["suppression_id"]
    assert supp["unit_price_cents"] == 400 and supp["max_blocks_estimate"] == 2
    assert cash("user:bob") == pytest.approx(100000.0 - 8.0)
    # After batch 1, 8 was settled from promotion escrow to revenue; the
    # remaining escrow is 16 (promotion) + 8 (suppression) = 24.
    assert balance_summary()["escrow"] == pytest.approx(16.0 + 8.0)

    # Batch 2 is blocked; batch 3 sends because the suppression budget is used up.
    b2 = send_due(env, at(18))
    assert b2["processed"] == 1 and b2["sent_count"] == 0 and b2["blocked_count"] == 2
    assert b2["channel_fee_cents"] == expected["channel_fee_cents"]
    assert b2["refunded_cents"] == expected["refunded_cents"]
    assert b2["suppression_paid_cents"] == 800
    b3 = send_due(env, at(30))
    assert b3["processed"] == 1 and b3["sent_count"] == 2 and b3["blocked_count"] == 0

    final = news_promotion.get_promotion(promo_id, actor_id="user:alice")
    assert final["status"] == "COMPLETED"
    assert final["sent_count"] == 4 and final["blocked_count"] == 2 and final["failed_count"] == 0
    assert final["reserved_cents"] == 2400
    assert final["spent_cents"] == 1600
    assert final["channel_fee_cents"] == expected["channel_fee_cents"]
    assert final["refunded_cents"] == expected["refunded_cents"]
    assert final["outlay_cents"] == expected["outlay_cents"]
    assert final["remaining_escrow_cents"] == 0
    assert final["batches"][0]["sent_count"] == 2
    assert final["batches"][1]["blocked_count"] == 2
    assert final["batches"][2]["sent_count"] == 2
    assert cash("user:alice") == pytest.approx(expected["alice_cash"])
    assert cash("user:bob") == pytest.approx(100000.0 - 8.0)

    # Real deliveries/receipts exist only for the four actually sent recipients
    # (plus Bob's pre-existing readable copy); blocked recipients got nothing.
    # Query receipts independently of plan_id since manual deliveries have no plan.
    promo_recipients = sorted(
        r["user_id"]
        for r in env.get_connection().execute(
            "SELECT user_id FROM news_delivery_receipts WHERE plan_id = ?", (f"econ-promo:{promo_id}",)
        ).fetchall()
    )
    assert promo_recipients == ["user:p1", "user:p2", "user:p5", "user:p6"]
    for blocked_user in ("user:p3", "user:p4"):
        assert count_rows(
            "SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ? AND to_player_id = ?",
            (root_id, blocked_user),
        ) == 0
        assert count_rows(
            "SELECT COUNT(*) FROM news_delivery_receipts WHERE variant_id = ? AND user_id = ?",
            (root_id, blocked_user),
        ) == 0
    # Batch receipts: batch 0 has 2, blocked batch 1 has 0, batch 2 has 2.
    for step, expected_count in (("batch-0", 2), ("batch-1", 0), ("batch-2", 2)):
        assert count_rows(
            "SELECT COUNT(*) FROM news_delivery_receipts WHERE plan_id = ? AND step_id = ?",
            (f"econ-promo:{promo_id}", step),
        ) == expected_count
    assert count_rows(
        "SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)
    ) == 1 + 4

    public_supp = news_suppression.get_suppression(supp_id, actor_id="user:bob")
    assert public_supp["status"] == "ACTIVE"
    assert public_supp["reserved_cents"] == 800 and public_supp["spent_cents"] == 800
    assert public_supp["remaining_cents"] == 0 and public_supp["blocked_count"] == 2
    assert public_supp["refunded_cents"] == 0
    # Owner audit is aggregate-only: no promoter / recipients / counterparties.
    assert promo_id not in str(public_supp)
    for forbidden in ("user:p1", "user:p3", "batch-0"):
        assert forbidden not in str(public_supp)
        assert forbidden not in str(final)

    summary = balance_summary()
    assert summary["escrow"] == pytest.approx(0.0)
    assert summary["revenue"] == pytest.approx(expected["revenue_cents"] / 100.0)
    assert summary["reconcile"]["unbalanced_events"] == []
    assert summary["total"] == pytest.approx(initial_total)

    # Decisions: one row per opportunity, six promo decisions (four allowed,
    # two blocked), and each blocked opportunity charged exactly once.
    decisions = econ_db.list_decision_rows(promotion_id=promo_id)
    assert len(decisions) == 6
    blocked_decisions = [d for d in decisions if int(d["suppressed"]) == 1]
    assert len(blocked_decisions) == 2
    assert all(int(d["channel_blocked"]) == 1 for d in blocked_decisions)
    assert len({d["opportunity_id"] for d in decisions}) == 6
    assert all(
        int(d["channel_fee_cents"]) == (100 if ratio == "0.25" else 400)
        and int(d["suppression_cost_cents"]) == 400
        for d in blocked_decisions
    )
    assert all(int(d["refund_cents"]) == (300 if ratio == "0.25" else 0) for d in blocked_decisions)

    # No prior delivery/trade row was deleted or rewritten by suppression.
    bob_delivery = env.get_connection().execute(
        "SELECT delivery_id, delivered_at FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'user:bob'",
        (root_id,),
    ).fetchone()
    assert bob_delivery is not None and bob_delivery["delivery_id"]


@pytest.mark.parametrize("offset, batch1_blocked", [(-1, True), (1, False)])
def test_cutoff_one_second_before_after_and_late_batch(economy_env, monkeypatch, offset, batch1_blocked):
    """Suppression is eligible only if accepted no later than the batch cutoff,
    evaluated even when the batch handler runs late; 1s before/after differs."""
    env = economy_env
    _make_players()
    initial_total = balance_summary()["total"]
    _force(monkeypatch, price="5", first=6, interval=12, batches=3, fee_ratio="0.25")
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-CUTOFF")
    deliver(svc, root_id, "user:bob", sender="user:alice")
    recipients = ["user:p1", "user:p2", "user:p3", "user:p4", "user:p5", "user:p6"]
    promo = _promo(env, root_id, recipients, now=at(0))
    promo_id = promo["promotion_id"]

    # Cutoff for batch 1 is t+6.  -1s => accepted t+5 (eligible); +1s => t+7
    # (after cutoff; must only affect batch 2 even though batch 1 runs at t+8).
    supp = news_suppression.accept_suppression(
        "user:bob",
        target_variant_id=root_id,
        scope="VERSION",
        budget_cash=10.0,
        ttl_seconds=60,
        now=at(6 + offset),
    )
    supp_id = supp["suppression_id"]

    b1 = send_due(env, at(8))  # late batch handler; delivery time must be actual t+8
    assert b1["processed"] == 1
    assert b1["sent_count"] == (0 if batch1_blocked else 2)
    assert b1["blocked_count"] == (2 if batch1_blocked else 0)
    if not batch1_blocked:
        # Batch 1 deliveries happened at actual execution time t+8, not the
        # scheduled cutoff t+6 (no backdating).
        delivered_times = {
            r["delivered_at"]
            for r in env.get_connection().execute(
                "SELECT delivered_at FROM news_deliveries WHERE variant_id = ? AND to_player_id IN ('user:p1','user:p2')",
                (root_id,),
            ).fetchall()
        }
        assert delivered_times == {at(8).isoformat()}
        b1_deliveries = env.get_connection().execute(
            "SELECT delivery_id, to_player_id, delivered_at FROM news_deliveries "
            "WHERE variant_id = ? AND to_player_id IN ('user:p1','user:p2') ORDER BY to_player_id",
            (root_id,),
        ).fetchall()
    else:
        b1_deliveries = []
        assert count_rows(
            "SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ? AND to_player_id IN ('user:p1','user:p2')",
            (root_id,),
        ) == 0

    b2 = send_due(env, at(18))
    assert b2["processed"] == 1
    if batch1_blocked:
        # Budget was fully consumed on batch 1; batch 2 sends normally.
        assert b2["sent_count"] == 2 and b2["blocked_count"] == 0
    else:
        # Batch 1 was already sent; suppression applies from batch 2 onward.
        assert b2["sent_count"] == 0 and b2["blocked_count"] == 2
    b3 = send_due(env, at(30))
    assert b3["processed"] == 1 and b3["sent_count"] == 2 and b3["blocked_count"] == 0

    final = news_promotion.get_promotion(promo_id, actor_id="user:alice")
    assert final["sent_count"] == 4 and final["blocked_count"] == 2
    assert final["outlay_cents"] == 2250  # 4*500 sent + 2*125 channel fee
    assert final["refunded_cents"] == 750  # 2 * (500-125)
    assert cash("user:alice") == pytest.approx(100000.0 - 22.50)
    assert cash("user:bob") == pytest.approx(100000.0 - 10.0)
    public_supp = news_suppression.get_suppression(supp_id, actor_id="user:bob")
    assert public_supp["spent_cents"] == 1000 and public_supp["remaining_cents"] == 0
    assert public_supp["blocked_count"] == 2

    # Already-delivered batch-1 copies are never recalled by later suppression.
    for row in b1_deliveries:
        still = env.get_connection().execute(
            "SELECT delivery_id, to_player_id, delivered_at FROM news_deliveries WHERE delivery_id = ?",
            (row["delivery_id"],),
        ).fetchone()
        assert still is not None
        assert still["to_player_id"] == row["to_player_id"]
        assert still["delivered_at"] == row["delivered_at"]
        assert count_rows(
            "SELECT COUNT(*) FROM news_delivery_receipts WHERE delivery_id = ?", (row["delivery_id"],)
        ) == 1

    summary = balance_summary()
    assert summary["escrow"] == pytest.approx(0.0)
    assert summary["revenue"] == pytest.approx((2000 + 250 + 1000) / 100.0)
    assert summary["reconcile"]["unbalanced_events"] == []
    assert summary["total"] == pytest.approx(initial_total)


def test_exact_version_priority_source_shared_and_one_charge_per_opportunity(economy_env, monkeypatch):
    env = economy_env
    _make_players()
    initial_total = balance_summary()["total"]
    _force(monkeypatch, price="5", first=6, interval=12, batches=1, fee_ratio="0.25")
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-SHARED")
    deliver(svc, root_id, "user:bob", sender="user:alice")  # Bob can read the source root.
    v1, _ = svc.mutate_variant(parent_variant_id=root_id, editor_id="user:alice", new_text="V1-SHARED")
    v2, _ = svc.mutate_variant(parent_variant_id=root_id, editor_id="user:alice", new_text="V2-SHARED")
    deliver(svc, v1, "user:bob", sender="user:alice")  # Bob can read the exact V1 target.

    # Three promotions in one due batch: two V1, one V2 (same source).
    p1 = _promo(env, v1, ["user:p1", "user:p2"], now=at(0))
    p2 = _promo(env, v1, ["user:p3", "user:p4"], now=at(0))
    p3 = _promo(env, v2, ["user:p5", "user:p6"], now=at(0))

    # Two exact V1 budgets (10 each = 2 blocks) and one shared source budget
    # (20 = 4 blocks), accepted before the t+6 cutoff.
    exact1 = news_suppression.accept_suppression(
        "user:bob", target_variant_id=v1, scope="VERSION", budget_cash=10.0, ttl_seconds=60, now=at(1)
    )
    exact2 = news_suppression.accept_suppression(
        "user:bob", target_variant_id=v1, scope="VERSION", budget_cash=10.0, ttl_seconds=60, now=at(2)
    )
    source = news_suppression.accept_suppression(
        "user:bob", target_variant_id=root_id, scope="SOURCE", budget_cash=20.0, ttl_seconds=60, now=at(3)
    )
    assert source["scope"] == "SOURCE" and source["target_variant_id"] is None
    assert source["source_group"] == card_id
    assert cash("user:bob") == pytest.approx(100000.0 - 40.0)

    result = send_due(env, at(6))
    assert result["processed"] == 3
    assert result["blocked_count"] == 6 and result["sent_count"] == 0
    # Exact FIFO: p1/p2 use exact1, p3/p4 use exact2; V2's p5/p6 use source.
    for supp_id, expected_blocked in ((exact1["suppression_id"], 2), (exact2["suppression_id"], 2), (source["suppression_id"], 2)):
        public = news_suppression.get_suppression(supp_id, actor_id="user:bob")
        assert public["blocked_count"] == expected_blocked
        assert public["spent_cents"] == expected_blocked * 500
        decisions = econ_db.list_decision_rows(suppression_id=supp_id)
        assert len(decisions) == expected_blocked
    assert news_suppression.get_suppression(exact1["suppression_id"], actor_id="user:bob")["remaining_cents"] == 0
    assert news_suppression.get_suppression(exact2["suppression_id"], actor_id="user:bob")["remaining_cents"] == 0
    source_public = news_suppression.get_suppression(source["suppression_id"], actor_id="user:bob")
    assert source_public["spent_cents"] == 1000 and source_public["remaining_cents"] == 1000

    # Every blocked opportunity has exactly one suppression decision/charge.
    all_decisions = econ_db.list_decision_rows()
    blocked = [d for d in all_decisions if int(d["suppressed"]) == 1]
    assert len(blocked) == 6
    assert len({d["opportunity_id"] for d in blocked}) == 6
    assert all(int(d["channel_fee_cents"]) == 125 and int(d["refund_cents"]) == 375 for d in blocked)
    assert all(int(d["suppression_cost_cents"]) == 500 for d in blocked)
    # No deliveries to any promoted recipient; Bob's two manual readable copies remain.
    assert count_rows(
        "SELECT COUNT(*) FROM news_deliveries WHERE variant_id IN (?, ?) AND to_player_id LIKE 'user:p%'",
        (v1, v2),
    ) == 0
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'user:bob'", (v1,)) == 1

    # Phase 2: promote V1 again after both exact budgets are exhausted.  Source
    # budget is shared across branches and now covers V1 as well.
    p4 = _promo(env, v1, ["user:p1", "user:p2"], now=at(6))
    send_due(env, at(12))
    assert news_suppression.get_suppression(source["suppression_id"], actor_id="user:bob")["spent_cents"] == 2000
    assert news_suppression.get_suppression(source["suppression_id"], actor_id="user:bob")["remaining_cents"] == 0
    assert news_suppression.get_suppression(exact1["suppression_id"], actor_id="user:bob")["spent_cents"] == 1000
    assert news_suppression.get_suppression(exact2["suppression_id"], actor_id="user:bob")["spent_cents"] == 1000
    assert news_suppression.get_suppression(source["suppression_id"], actor_id="user:bob")["blocked_count"] == 4

    final_p1 = news_promotion.get_promotion(p1["promotion_id"], actor_id="user:alice")
    final_p2 = news_promotion.get_promotion(p2["promotion_id"], actor_id="user:alice")
    final_p3 = news_promotion.get_promotion(p3["promotion_id"], actor_id="user:alice")
    final_p4 = news_promotion.get_promotion(p4["promotion_id"], actor_id="user:alice")
    for final in (final_p1, final_p2, final_p3, final_p4):
        assert final["status"] == "COMPLETED"
        assert final["sent_count"] == 0 and final["blocked_count"] == 2
        assert final["channel_fee_cents"] == 250 and final["refunded_cents"] == 750
        assert final["outlay_cents"] == 250
    # Four promos reserved 40, all blocked: 10 channel fees + 30 refunds; Bob
    # paid 40 suppression; promotion channel fees 10; revenue 50; escrow 0.
    assert cash("user:alice") == pytest.approx(100000.0 - 10.0)
    assert cash("user:bob") == pytest.approx(100000.0 - 40.0)
    summary = balance_summary()
    assert summary["escrow"] == pytest.approx(0.0)
    assert summary["revenue"] == pytest.approx(50.0)
    assert summary["reconcile"]["unbalanced_events"] == []
    assert summary["total"] == pytest.approx(initial_total)

    # Aggregate-only public suppression views: no promoter, recipients, or
    # blocked branch ids leak through SOURCE scope.
    for supp_id in (exact1["suppression_id"], exact2["suppression_id"], source["suppression_id"]):
        public_text = str(news_suppression.get_suppression(supp_id, actor_id="user:bob"))
        for promotion in (p1, p2, p3, p4):
            assert promotion["promotion_id"] not in public_text
        for forbidden in ("user:p1", "user:p3", "user:p5", "batch-0"):
            assert forbidden not in public_text
    assert v1 not in str(news_suppression.get_suppression(source["suppression_id"], actor_id="user:bob"))
    assert v2 not in str(news_suppression.get_suppression(source["suppression_id"], actor_id="user:bob"))


def test_natural_hook_idempotent_consumes_once_and_late_suppression_cannot_block(economy_env, monkeypatch):
    env = economy_env
    _make_players(("user:p1", "user:p2", "user:p3"))
    initial_total = balance_summary()["total"]
    _force(monkeypatch, price="5", first=6, interval=12, batches=1, fee_ratio="0.25")
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-NATURAL")
    deliver(svc, root_id, "user:bob", sender="user:alice")
    common = dict(
        channel="NATURAL",
        variant_id=root_id,
        root_variant_id=root_id,
        source_group=card_id,
        actor_id="user:alice",
        price_per_delivery=None,
    )
    before = balance_summary()

    # Natural send check before any suppression: allowed and durably recorded
    # as ALLOWED (so later suppression cannot retroactively block this one).
    ok0 = news_suppression.pre_send_check(
        opportunity_id="edge-0", to_user="user:p1", dedupe_key="natural:edge-0", now=at(0), **common
    )
    assert ok0["allowed"] is True and ok0["suppressed"] is False
    assert ok0["channel_blocked"] is False and ok0["cost_cents"] == 0
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 1  # Bob only

    supp1 = news_suppression.accept_suppression(
        "user:bob", target_variant_id=root_id, scope="VERSION", budget_cash=10.0, ttl_seconds=30, now=at(1)
    )
    # Re-checking edge-0 returns the stored ALLOWED decision; no budget is used.
    ok0_again = news_suppression.pre_send_check(
        opportunity_id="edge-0", to_user="user:p1", dedupe_key="natural:edge-0", now=at(2), **common
    )
    assert ok0_again["allowed"] is True and ok0_again["replay"] is True and ok0_again["cost_cents"] == 0
    assert news_suppression.get_suppression(supp1["suppression_id"], actor_id="user:bob")["spent_cents"] == 0

    # New natural opportunities consume 5 cash each from Bob's budget; there is
    # no promoter and no channel fee. Replays never charge twice.
    blocked1 = news_suppression.pre_send_check(
        opportunity_id="edge-1", to_user="user:p1", dedupe_key="natural:edge-1", now=at(2), **common
    )
    assert blocked1["allowed"] is False and blocked1["suppressed"] is True
    assert blocked1["channel_blocked"] is False and blocked1["reason"] == "SUPPRESSED_BY_BUDGET"
    assert blocked1["cost_cents"] == 500 and blocked1["suppression_cost_cents"] == 500
    assert blocked1["channel_fee_cents"] == 0 and blocked1["refund_cents"] == 0
    assert blocked1["suppression_id"] == supp1["suppression_id"]
    assert blocked1["budget_scope"] == "VERSION" and blocked1["remaining_budget_cents"] == 500
    blocked1_replay = news_suppression.pre_send_check(
        opportunity_id="edge-1", to_user="user:p1", dedupe_key="natural:edge-1", now=at(3), **common
    )
    assert blocked1_replay["suppressed"] is True and blocked1_replay["replay"] is True
    assert blocked1_replay["cost_cents"] == 500
    assert news_suppression.get_suppression(supp1["suppression_id"], actor_id="user:bob")["spent_cents"] == 500

    blocked2 = news_suppression.pre_send_check(
        opportunity_id="edge-2", to_user="user:p2", dedupe_key="natural:edge-2", now=at(3), **common
    )
    assert blocked2["suppressed"] is True and blocked2["remaining_budget_cents"] == 0
    allowed3 = news_suppression.pre_send_check(
        opportunity_id="edge-3", to_user="user:p3", dedupe_key="natural:edge-3", now=at(4), **common
    )
    assert allowed3["allowed"] is True and allowed3["suppressed"] is False and allowed3["cost_cents"] == 0
    assert news_suppression.get_suppression(supp1["suppression_id"], actor_id="user:bob")["spent_cents"] == 1000
    # Natural checks never create promotion deliveries/receipts or promotions.
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 1
    assert count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 0
    assert count_rows("SELECT COUNT(*) FROM news_economy_promotion_batches") == 0
    assert cash("user:bob") == pytest.approx(100000.0 - 10.0)
    assert balance_summary()["revenue"] == pytest.approx(10.0)

    # MANUAL private sharing is not suppressible.
    with pytest.raises(NewsEconomyError) as exc:
        news_suppression.pre_send_check(
            opportunity_id="manual-1",
            to_user="user:p1",
            dedupe_key="manual:manual-1",
            now=at(4),
            **{**common, "channel": "MANUAL"},
        )
    assert exc.value.code == "INVALID_CHANNEL"
    assert count_rows("SELECT COUNT(*) FROM news_economy_decisions") == 4  # edges 0-3 only

    # Expiry during a natural check releases the unused budget before matching.
    supp2 = news_suppression.accept_suppression(
        "user:bob", target_variant_id=root_id, scope="VERSION", budget_cash=10.0, ttl_seconds=10, now=at(5)
    )
    blocked4 = news_suppression.pre_send_check(
        opportunity_id="edge-4", to_user="user:p1", dedupe_key="natural:edge-4", now=at(6), **common
    )
    assert blocked4["suppressed"] is True and blocked4["remaining_budget_cents"] == 500
    # Advance past supp2 expiry (t+15).  The hook releases the remaining 5 cash
    # and treats edge-5 as allowed; suppression1 (t+31 expiry) has no budget left.
    allowed5 = news_suppression.pre_send_check(
        opportunity_id="edge-5", to_user="user:p2", dedupe_key="natural:edge-5", now=at(16), **common
    )
    assert allowed5["allowed"] is True and allowed5["suppressed"] is False and allowed5["cost_cents"] == 0
    supp2_public = news_suppression.get_suppression(supp2["suppression_id"], actor_id="user:bob")
    assert supp2_public["status"] == "RELEASED"
    assert supp2_public["spent_cents"] == 500 and supp2_public["refunded_cents"] == 500
    assert supp2_public["remaining_cents"] == 0
    assert cash("user:bob") == pytest.approx(100000.0 - 15.0)  # -10 -10 +5 refund
    summary = balance_summary()
    assert summary["revenue"] == pytest.approx(15.0)
    assert summary["escrow"] == pytest.approx(0.0)
    assert summary["reconcile"]["unbalanced_events"] == []
    assert summary["total"] == pytest.approx(initial_total)

    # At t+32 suppression1's zero remaining budget is also released idempotently.
    rel = news_suppression.release_expired(now=at(32))
    assert rel["released_count"] == 1 and rel["total_refunded_cents"] == 0
    assert news_suppression.get_suppression(supp1["suppression_id"], actor_id="user:bob")["status"] == "RELEASED"
    assert news_suppression.get_suppression(supp2["suppression_id"], actor_id="user:bob")["status"] == "RELEASED"
    assert cash("user:bob") == pytest.approx(100000.0 - 15.0)

    # Decisions are one-per-opportunity and don't leak recipients in the hook output.
    decision_rows = econ_db.list_decision_rows()
    assert {d["opportunity_id"] for d in decision_rows} == {"edge-0", "edge-1", "edge-2", "edge-3", "edge-4", "edge-5"}
    assert len(decision_rows) == 6
    assert "to_user" not in str(blocked1) and "user:p" not in str(blocked1)


def test_expiry_release_handler_idempotent_and_lazy(economy_env, monkeypatch):
    env = economy_env
    initial_total = balance_summary()["total"]
    _force(monkeypatch, price="5", first=6, interval=12, batches=1, fee_ratio="0.25")
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-EXPIRE")
    deliver(svc, root_id, "user:bob", sender="user:alice")
    supp = news_suppression.accept_suppression(
        "user:bob", target_variant_id=root_id, scope="VERSION", budget_cash=10.0, ttl_seconds=5, now=at(0)
    )
    supp_id = supp["suppression_id"]
    assert supp["expires_at"] == at(5).isoformat()
    assert cash("user:bob") == pytest.approx(99990.0)
    assert balance_summary()["escrow"] == pytest.approx(10.0)

    early = news_suppression.release_expired(now=at(4))
    assert early["released_count"] == 0
    assert cash("user:bob") == pytest.approx(99990.0)
    assert news_suppression.get_suppression(supp_id, actor_id="user:bob", now=at(4))["status"] == "ACTIVE"

    payload = {"kind": "suppression", "id": supp_id, "release_at": at(5).isoformat()}
    not_due = news_suppression.handle_economy_release_task({"payload": payload}, now=at(4))
    assert not_due["status"] == "DEFERRED" and not_due["outcome"] == "NOT_DUE"
    assert not_due["due_at"] == at(5).isoformat()
    released = news_suppression.handle_economy_release_task({"payload": payload}, now=at(5))
    assert released["status"] == "RELEASED" and released["refunded_cents"] == 1000
    assert cash("user:bob") == pytest.approx(100000.0)
    again = news_suppression.handle_economy_release_task({"payload": payload}, now=at(6))
    assert again["status"] == "ALREADY_RELEASED" and again["refunded_cents"] == 0
    assert cash("user:bob") == pytest.approx(100000.0)
    public = news_suppression.get_suppression(supp_id, actor_id="user:bob", now=at(6))
    assert public["status"] == "RELEASED" and public["refunded_cents"] == 1000
    assert public["remaining_cents"] == 0
    summary = balance_summary()
    assert summary["escrow"] == pytest.approx(0.0) and summary["revenue"] == pytest.approx(0.0)
    assert summary["total"] == pytest.approx(initial_total)
    assert summary["reconcile"]["unbalanced_events"] == []

    # Lazy maintenance through the owner's audit read also releases unused budget.
    supp2 = news_suppression.accept_suppression(
        "user:bob", target_variant_id=root_id, scope="VERSION", budget_cash=10.0, ttl_seconds=5, now=at(10)
    )
    assert cash("user:bob") == pytest.approx(99990.0)
    public2 = news_suppression.get_suppression(supp2["suppression_id"], actor_id="user:bob", now=at(16))
    assert public2["status"] == "RELEASED" and public2["refunded_cents"] == 1000
    assert cash("user:bob") == pytest.approx(100000.0)
    assert news_suppression.handle_economy_release_task({"payload": {"kind": "other", "id": "x", "release_at": at(16).isoformat()}}, now=at(16))["status"] == "NOT_APPLICABLE"
    assert news_suppression.handle_economy_release_task({"payload": {"kind": "suppression", "id": "missing", "release_at": at(16).isoformat()}}, now=at(16))["status"] == "NOT_FOUND"


def test_suppression_oracle_permissions_scope_and_invalid_inputs(economy_env, monkeypatch):
    env = economy_env
    initial_total = balance_summary()["total"]
    _force(monkeypatch, price="5", first=6, interval=12, batches=1, fee_ratio="0.25")
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-ORACLE")
    v1, _ = svc.mutate_variant(parent_variant_id=root_id, editor_id="user:alice", new_text="V1-ORACLE")
    before = balance_summary()

    # Bob cannot read root/v1 yet: missing and unreadable targets give the same
    # generic answer (no existence / branch oracle), and no rows/cash move.
    for target_id in (root_id, v1, "no-such-variant"):
        with pytest.raises(NewsEconomyError) as exc:
            news_suppression.quote_suppression(
                "user:bob", target_variant_id=target_id, scope="VERSION", budget_cash=10.0, now=at(0)
            )
        assert exc.value.status_code == 404 and exc.value.detail == "variant not accessible"
        with pytest.raises(NewsEconomyError) as exc2:
            news_suppression.accept_suppression(
                "user:bob", target_variant_id=target_id, scope="VERSION", budget_cash=10.0, now=at(0)
            )
        assert exc2.value.status_code == 404 and exc2.value.detail == "variant not accessible"
    for bad_group in ("no-such-card", card_id):
        with pytest.raises(NewsEconomyError) as exc:
            news_suppression.quote_suppression(
                "user:bob", source_group=bad_group, scope="SOURCE", budget_cash=10.0, now=at(0)
            )
        assert exc.value.status_code == 404 and exc.value.detail == "variant not accessible"
    assert count_rows("SELECT COUNT(*) FROM news_economy_suppressions") == 0
    assert cash("user:bob") == pytest.approx(100000.0)
    assert balance_summary() == before

    # Invalid inputs are business refusals without writes.
    deliver(svc, root_id, "user:bob", sender="user:alice")
    invalid_cases = [
        dict(budget_cash=0, target_variant_id=root_id),
        dict(budget_cash=-5, target_variant_id=root_id),
        dict(budget_cash="NaN", target_variant_id=root_id),
        dict(budget_cash=10, target_variant_id=root_id, ttl_seconds=0),
        dict(budget_cash=10, target_variant_id=root_id, expires_at="2020-01-01T00:00:00+00:00"),
        dict(budget_cash=10, target_variant_id=root_id, scope="SOURCE", source_group="wrong-card"),
        dict(budget_cash=10, scope="VERSION"),
        dict(budget_cash=10, scope="ACTOR", target_variant_id=root_id),
        dict(budget_cash=10, source_group=card_id, scope="SOURCE", target_variant_id=root_id, expires_at="not-a-date"),
    ]
    for kwargs in invalid_cases:
        with pytest.raises(NewsEconomyError) as exc:
            news_suppression.accept_suppression("user:bob", now=at(0), **kwargs)
        assert exc.value.status_code in (400, 404), kwargs
    assert count_rows("SELECT COUNT(*) FROM news_economy_suppressions") == 0
    assert cash("user:bob") == pytest.approx(100000.0)

    # Exact suppression of V1 does not affect unknown sibling V2; Bob can buy
    # exact V1 (he does not need to read V2) and a SOURCE budget by source_group.
    deliver(svc, v1, "user:bob", sender="user:alice")
    exact = news_suppression.accept_suppression(
        "user:bob", target_variant_id=v1, scope="VERSION", budget_cash=10.0, ttl_seconds=60, now=at(1)
    )
    source = news_suppression.accept_suppression(
        "user:bob", source_group=card_id, scope="SOURCE", budget_cash=10.0, ttl_seconds=60, now=at(2)
    )
    assert exact["target_variant_id"] == v1 and exact["source_group"] == card_id
    assert source["target_variant_id"] is None and source["source_group"] == card_id
    assert cash("user:bob") == pytest.approx(100000.0 - 20.0)
    # Other players cannot read Bob's suppression status (generic 404).
    for actor in ("user:alice", "user:carol"):
        with pytest.raises(NewsEconomyError) as exc:
            news_suppression.get_suppression(exact["suppression_id"], actor_id=actor, now=at(2))
        assert exc.value.status_code == 404 and "not found" in exc.value.detail
    public = news_suppression.get_suppression(exact["suppression_id"], actor_id="user:bob", now=at(2))
    assert v1 in str(public)  # buyer already knows the exact target they bought
    assert "user:alice" not in str(public) and "ROOT-ORACLE" not in str(public)
    # Trusted system / operator actors cannot use the player suppression service.
    for actor in ("system:news_economy_revenue", "gm"):
        with pytest.raises(NewsEconomyError) as exc:
            news_suppression.accept_suppression(
                actor, target_variant_id=v1, budget_cash=10.0, now=at(2)
            )
        assert exc.value.status_code == 403
    # No source suppression matches a different source.
    other_card, other_root = create_root_news(svc, owner="user:alice", text="OTHER-ROOT")
    deliver(svc, other_root, "user:bob", sender="user:alice")
    other_src = news_suppression.accept_suppression(
        "user:bob", source_group=other_card, scope="SOURCE", budget_cash=5.0, ttl_seconds=60, now=at(3)
    )
    allowed = news_suppression.pre_send_check(
        channel="NATURAL", opportunity_id="edge-other", variant_id=v1, root_variant_id=root_id,
        source_group=card_id, actor_id="user:alice", to_user="user:p1", now=at(4),
    )
    # Exact V1 budget (10) matches first, so it blocks using exact scope.
    assert allowed["suppressed"] is True and allowed["budget_scope"] == "VERSION"
    assert allowed["suppression_id"] == exact["suppression_id"]
    assert other_src["suppression_id"] != exact["suppression_id"]
    assert news_suppression.get_suppression(other_src["suppression_id"], actor_id="user:bob", now=at(4))["spent_cents"] == 0
    assert balance_summary()["total"] == pytest.approx(initial_total)


def test_invalid_suppression_config_refuses_cleanly(economy_env, monkeypatch):
    env = economy_env
    _force(monkeypatch, price="5", first=6, interval=12, batches=1, fee_ratio="0.25")
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-BADSUPPCFG")
    deliver(svc, root_id, "user:bob", sender="user:alice")
    before_cash = cash("user:bob")
    cases = [
        {"IF_NEWS_PROMOTION_PRICE_PER_DELIVERY": "0"},
        {"IF_NEWS_PROMOTION_PRICE_PER_DELIVERY": "abc"},
        {"IF_NEWS_PROMOTION_PRICE_PER_DELIVERY": "inf"},
        {"IF_NEWS_SUPPRESSION_BLOCKED_PROMO_FEE_RATIO": "1.1"},
        {"IF_NEWS_SUPPRESSION_BLOCKED_PROMO_FEE_RATIO": "-0.2"},
        {"IF_NEWS_SUPPRESSION_DEFAULT_TTL_SECONDS": "0"},
        {"IF_NEWS_SUPPRESSION_DEFAULT_TTL_SECONDS": "abc"},
        {"IF_NEWS_SUPPRESSION_DEFAULT_TTL_SECONDS": "1e12"},
        {"IF_NEWS_SUPPRESSION_MAX_TTL_SECONDS": "0"},
        {"IF_NEWS_SUPPRESSION_MAX_TTL_SECONDS": "abc"},
    ]
    for index, patch in enumerate(cases):
        # Reset to valid baseline, then apply the invalid key.
        for key in (
            "IF_NEWS_PROMOTION_PRICE_PER_DELIVERY",
            "IF_NEWS_SUPPRESSION_BLOCKED_PROMO_FEE_RATIO",
            "IF_NEWS_SUPPRESSION_DEFAULT_TTL_SECONDS",
            "IF_NEWS_SUPPRESSION_MAX_TTL_SECONDS",
        ):
            monkeypatch.delenv(key, raising=False)
        set_economy_env(monkeypatch, price="5", fee_ratio="0.25")
        for key, value in patch.items():
            monkeypatch.setenv(key, value)
        with pytest.raises(Exception) as exc:
            news_suppression.quote_suppression(
                "user:bob", target_variant_id=root_id, scope="VERSION",
                budget_cash=10.0, ttl_seconds=60, now=at(0),
            )
        assert getattr(exc.value, "code", "") == "ECONOMY_CONFIG_INVALID", patch
        with pytest.raises(Exception) as exc2:
            news_suppression.accept_suppression(
                "user:bob", target_variant_id=root_id, scope="VERSION",
                budget_cash=10.0, ttl_seconds=60, request_key=f"bad-supp-{index}", now=at(0),
            )
        assert getattr(exc2.value, "code", "") == "ECONOMY_CONFIG_INVALID", patch
        assert cash("user:bob") == pytest.approx(before_cash)
        assert count_rows("SELECT COUNT(*) FROM news_economy_suppressions") == 0
        assert count_rows("SELECT COUNT(*) FROM news_economy_requests") == 0
        assert count_rows("SELECT COUNT(*) FROM news_economy_quotes") == 0
