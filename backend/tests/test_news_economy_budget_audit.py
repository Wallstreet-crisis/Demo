"""M3 conservation, restart, concurrency, failure/retry and budget fairness."""

from __future__ import annotations

import threading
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
from ifrontier.infra.sqlite.db import close_connection
from ifrontier.infra.sqlite.ledger import apply_trade_executed, create_account, get_snapshot
from ifrontier.infra.sqlite.news_economy import NewsEconomyError
from ifrontier.services import news_promotion, news_promotion_settle, news_suppression


def at(seconds: float):
    return DEFAULT_NOW + timedelta(seconds=float(seconds))


def _make_players(names, cash_value=1000.0):
    for name in names:
        create_account(name, owner_type="user", initial_cash=cash_value)
        news_db.create_user(name)


def _force(monkeypatch, *, price="5", first=6, interval=12, batches=1, fee_ratio=None):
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


def _accept(env, root_id, recipients, *, now, key=None, actor="user:alice"):
    return news_promotion.accept_promotion(
        root_id,
        actor,
        recipient_ids=list(recipients),
        request_key=key or f"p-{uuid4()}",
        now=now,
    )


def _pair(fn_a, fn_b):
    """Run two callables at a barrier in separate threads with room context."""
    barrier = threading.Barrier(2)
    results: list = [None, None]
    errors: list = [None, None]

    def runner(index, fn):
        try:
            barrier.wait(timeout=15)
            results[index] = fn()
        except Exception as exc:  # recorded and asserted by caller
            errors[index] = exc

    threads = [
        threading.Thread(target=runner, args=(0, fn_a), daemon=True),
        threading.Thread(target=runner, args=(1, fn_b), daemon=True),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive(), "worker thread did not finish"
    return results, errors


def test_double_entry_ledger_and_conservation_for_promotion_and_suppression(economy_env, monkeypatch):
    env = economy_env
    _make_players(["user:p1", "user:p2", "user:p3", "user:p4"])
    _force(monkeypatch, price="5", first=6, interval=12, batches=2, fee_ratio="0.25")
    initial_total = balance_summary()["total"]
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-LEDGER")
    deliver(svc, root_id, "user:bob", sender="user:alice")
    promo = _accept(env, root_id, ["user:p1", "user:p2", "user:p3", "user:p4"], now=at(0))
    promo_id = promo["promotion_id"]
    assert promo["reserved_cents"] == 2000
    assert cash("user:alice") == pytest.approx(99980.0)

    # Batch 1: two real sends -> escrow -> revenue.
    b1 = send_due(env, at(6))
    assert b1["sent_count"] == 2
    # Suppression after batch 1's cutoff; batch 2 is blocked (2 opportunities).
    supp = news_suppression.accept_suppression(
        "user:bob", target_variant_id=root_id, scope="VERSION", budget_cash=10.0, ttl_seconds=60, now=at(7)
    )
    b2 = send_due(env, at(18))
    assert b2["blocked_count"] == 2 and b2["channel_fee_cents"] == 250 and b2["refunded_cents"] == 750
    assert b2["suppression_paid_cents"] == 1000

    # Expected cash flow (cents):
    #   Alice reserved 2000; sent 1000 (+fee 250 for 2 blocked); refunded 750;
    #   net outlay 1250.  Bob paid 1000 suppression.  Platform revenue 2250.
    assert cash("user:alice") == pytest.approx(100000.0 - 12.50)
    assert cash("user:bob") == pytest.approx(100000.0 - 10.00)
    final = news_promotion.get_promotion(promo_id, actor_id="user:alice")
    assert final["reserved_cents"] == final["spent_cents"] + final["channel_fee_cents"] + final["refunded_cents"] + final["released_cents"] == 2000
    assert final["spent_cents"] == 1000 and final["channel_fee_cents"] == 250 and final["refunded_cents"] == 750
    assert final["outlay_cents"] == 1250
    supp_public = news_suppression.get_suppression(supp["suppression_id"], actor_id="user:bob")
    assert supp_public["reserved_cents"] == 1000 and supp_public["spent_cents"] == 1000
    assert supp_public["remaining_cents"] == 0

    summary = balance_summary()
    assert summary["escrow"] == pytest.approx(0.0)
    assert summary["revenue"] == pytest.approx(22.50)
    assert summary["total"] == pytest.approx(initial_total)
    assert summary["reconcile"]["unbalanced_events"] == []
    # System accounts are real rows with owner_type='system' and non-negative cash.
    for row in econ_db.get_system_accounts():
        assert row["owner_type"] == "system"
        assert float(row["cash"]) >= -1e-9
    systems = {r["account_id"]: float(r["cash"]) for r in econ_db.get_system_accounts()}
    assert systems[econ_db.SYSTEM_PROMO_ESCROW] == pytest.approx(0.0)
    assert systems[econ_db.SYSTEM_SUPPRESSION_ESCROW] == pytest.approx(0.0)
    assert systems[econ_db.SYSTEM_REVENUE] == pytest.approx(22.50)
    assert count_rows("SELECT COUNT(*) FROM accounts WHERE cash < -1e-9") == 0

    # Every M3 ledger movement is a balanced two-row CASH/CASH event; no
    # spend_cash-burn rows without a counterpart.
    events = env.get_connection().execute(
        "SELECT event_id, COUNT(*) AS entries, ROUND(SUM(delta), 6) AS net, "
        "SUM(CASE WHEN asset_type = 'CASH' AND symbol = 'CASH' THEN 1 ELSE 0 END) AS cash_rows "
        "FROM ledger_entries WHERE event_id LIKE 'news-economy:%' GROUP BY event_id ORDER BY event_id"
    ).fetchall()
    assert len(events) == 10
    assert all(int(e["entries"]) == 2 and int(e["cash_rows"]) == 2 and abs(float(e["net"])) < 1e-6 for e in events)
    event_ids = [str(e["event_id"]) for e in events]
    assert sum(":reserve-promo:" in eid for eid in event_ids) == 1
    assert sum(":reserve-suppression:" in eid for eid in event_ids) == 1
    assert sum(":deliver:" in eid for eid in event_ids) == 2
    assert sum(":channel-fee:" in eid for eid in event_ids) == 2
    assert sum(":refund:" in eid for eid in event_ids) == 2
    assert sum(":suppression-block:" in eid for eid in event_ids) == 2
    reconcile = econ_db.reconcile_economy()
    assert reconcile["movement_events"] == 10 and reconcile["entry_rows"] == 20
    assert reconcile["unbalanced_events"] == []

    # The trade ledger / delivered copies are not part of M3 movements.
    buyer = "user:tbuy"
    seller = "user:tsell"
    create_account(buyer, owner_type="user", initial_cash=1000.0)
    create_account(seller, owner_type="user", initial_cash=0.0)
    news_db.create_user(buyer)
    news_db.create_user(seller)
    env.get_connection().execute(
        "INSERT OR REPLACE INTO positions(account_id, symbol, quantity) VALUES (?, 'BLUEGOLD', 10)",
        (seller,),
    )
    env.get_connection().commit()
    apply_trade_executed(
        buy_account_id=buyer, sell_account_id=seller, symbol="BLUEGOLD",
        price=10.0, quantity=5.0, event_id="trade-pre-suppression",
    )
    buyer_after = get_snapshot(buyer)
    seller_after = get_snapshot(seller)
    trade_rows = [
        tuple(r)
        for r in env.get_connection().execute(
            "SELECT entry_id, account_id, asset_type, symbol, delta, event_id FROM ledger_entries "
            "WHERE event_id = 'trade-pre-suppression' ORDER BY entry_id"
        ).fetchall()
    ]
    trade_count = count_rows("SELECT COUNT(*) FROM ledger_entries WHERE event_id = 'trade-pre-suppression'")
    # A second suppression and a blocked promo cannot alter the trade or the
    # already-delivered manual copy.
    supp2 = news_suppression.accept_suppression(
        "user:bob", target_variant_id=root_id, scope="VERSION", budget_cash=5.0, ttl_seconds=60, now=at(20)
    )
    promo2 = _accept(env, root_id, ["user:p1"], now=at(20))
    send_due(env, at(26))
    assert news_promotion.get_promotion(promo2["promotion_id"], actor_id="user:alice")["blocked_count"] == 1
    assert count_rows("SELECT COUNT(*) FROM ledger_entries WHERE event_id = 'trade-pre-suppression'") == trade_count
    assert get_snapshot(buyer).cash == buyer_after.cash
    assert get_snapshot(buyer).positions == buyer_after.positions
    assert get_snapshot(seller).cash == seller_after.cash
    assert get_snapshot(seller).positions == seller_after.positions
    assert [
        tuple(r)
        for r in env.get_connection().execute(
            "SELECT entry_id, account_id, asset_type, symbol, delta, event_id FROM ledger_entries "
            "WHERE event_id = 'trade-pre-suppression' ORDER BY entry_id"
        ).fetchall()
    ] == trade_rows
    assert count_rows(
        "SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'user:bob'", (root_id,)
    ) == 1
    assert news_suppression.get_suppression(supp2["suppression_id"], actor_id="user:bob")["blocked_count"] == 1
    assert balance_summary()["total"] == pytest.approx(initial_total + 1000.0)  # +1000 buyer funding; trade is internal
    assert balance_summary()["reconcile"]["unbalanced_events"] == []


def test_restart_and_idempotent_replay_preserve_money_and_deliveries(economy_env, monkeypatch):
    env = economy_env
    _make_players(["user:p1", "user:p2"])
    _force(monkeypatch, price="5", first=6, interval=12, batches=2, fee_ratio="0.25")
    initial_total = balance_summary()["total"]
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-RESTART")
    deliver(svc, root_id, "user:bob", sender="user:alice")
    args = dict(recipient_ids=["user:p1", "user:p2"], request_key="restart-promo")

    p1 = news_promotion.accept_promotion(root_id, "user:alice", now=at(0), **args)
    promo_id = p1["promotion_id"]
    assert p1["replayed"] is False
    assert cash("user:alice") == pytest.approx(99990.0)

    # Restart the room connection; replaying the same key must return the same
    # promotion without reserving again, and a changed payload must conflict.
    close_connection(env.room)
    replay = news_promotion.accept_promotion(root_id, "user:alice", now=at(1), **args)
    assert replay["replayed"] is True and replay["promotion_id"] == promo_id
    assert cash("user:alice") == pytest.approx(99990.0)
    assert count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 1
    with pytest.raises(NewsEconomyError) as exc:
        news_promotion.accept_promotion(root_id, "user:alice", recipient_ids=["user:p1"], request_key="restart-promo", now=at(2))
    assert exc.value.status_code == 409 and exc.value.code == "IDEMPOTENCY_CONFLICT"
    assert count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 1
    assert cash("user:alice") == pytest.approx(99990.0)

    # Restart between batches; the first batch is delivered exactly once and a
    # second handler/replay at the same time is a no-op.
    first = send_due(env, at(6))
    assert first["sent_count"] == 1
    close_connection(env.room)
    again = send_due(env, at(6))
    assert again["processed"] == 0
    replay_task = news_promotion.handle_promotion_batch_task(
        {"payload": {"promotion_id": promo_id, "batch_index": 0}}, now=at(6)
    )
    assert replay_task["status"] == "DONE" and replay_task["already_done"] is True
    close_connection(env.room)
    second = send_due(env, at(18))
    assert second["sent_count"] == 1
    final = news_promotion.get_promotion(promo_id, actor_id="user:alice")
    assert final["status"] == "COMPLETED" and final["sent_count"] == 2
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 3  # Bob + 2
    assert count_rows(
        "SELECT COUNT(*) FROM news_delivery_receipts WHERE plan_id = ?", (f"econ-promo:{promo_id}",)
    ) == 2
    assert cash("user:alice") == pytest.approx(99990.0)

    # Restart + suppression request replay + release handler idempotency.
    supp_args = dict(target_variant_id=root_id, scope="VERSION", budget_cash=10.0, ttl_seconds=10, request_key="restart-supp")
    s1 = news_suppression.accept_suppression("user:bob", now=at(20), **supp_args)
    assert cash("user:bob") == pytest.approx(99990.0)
    close_connection(env.room)
    s1_replay = news_suppression.accept_suppression("user:bob", now=at(21), **supp_args)
    assert s1_replay["replayed"] is True and s1_replay["suppression_id"] == s1["suppression_id"]
    assert cash("user:bob") == pytest.approx(99990.0)
    assert count_rows("SELECT COUNT(*) FROM news_economy_suppressions") == 1
    with pytest.raises(NewsEconomyError) as exc:
        news_suppression.accept_suppression(
            "user:bob", target_variant_id=root_id, scope="VERSION", budget_cash=20.0, ttl_seconds=10,
            request_key="restart-supp", now=at(21),
        )
    assert exc.value.code == "IDEMPOTENCY_CONFLICT"
    close_connection(env.room)
    released = news_suppression.handle_economy_release_task(
        {"payload": {"kind": "suppression", "id": s1["suppression_id"], "release_at": at(30).isoformat()}}, now=at(31)
    )
    assert released["status"] == "RELEASED" and released["refunded_cents"] == 1000
    close_connection(env.room)
    again_rel = news_suppression.handle_economy_release_task(
        {"payload": {"kind": "suppression", "id": s1["suppression_id"], "release_at": at(30).isoformat()}}, now=at(32)
    )
    assert again_rel["status"] == "ALREADY_RELEASED"
    assert cash("user:bob") == pytest.approx(100000.0)
    assert news_suppression.get_suppression(s1["suppression_id"], actor_id="user:bob", now=at(32))["status"] == "RELEASED"

    summary = balance_summary()
    assert summary["escrow"] == pytest.approx(0.0)
    assert summary["total"] == pytest.approx(initial_total)
    assert summary["reconcile"]["unbalanced_events"] == []
    assert cash("user:alice") == pytest.approx(99990.0)
    assert cash("user:bob") == pytest.approx(100000.0)


def test_concurrent_batch_handler_sends_once(economy_env, monkeypatch):
    env = economy_env
    _make_players(["user:p1", "user:p2"])
    _force(monkeypatch, price="5", first=6, interval=12, batches=1, fee_ratio="0.25")
    initial_total = balance_summary()["total"]
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-CONC")
    promo = _accept(env, root_id, ["user:p1", "user:p2"], now=at(0))
    promo_id = promo["promotion_id"]
    task = {"payload": {"promotion_id": promo_id, "batch_index": 0}}

    def call():
        with env.use_room():
            return news_promotion.handle_promotion_batch_task(task, now=at(6))

    results, errors = _pair(call, call)
    assert errors == [None, None]
    assert all(r["status"] == "DONE" for r in results)
    assert sum(1 for r in results if r.get("already_done") is True) == 1
    assert sum(int(r["sent_count"]) for r in results if not r.get("already_done")) == 2
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 2
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 2
    assert count_rows("SELECT COUNT(*) FROM news_delivery_receipts WHERE variant_id = ?", (root_id,)) == 2
    assert cash("user:alice") == pytest.approx(99990.0)
    assert count_rows(
        "SELECT COUNT(*) FROM ledger_entries WHERE event_id LIKE 'news-economy:deliver:%'"
    ) == 4  # 2 movements * 2 double-entry rows
    assert balance_summary()["revenue"] == pytest.approx(10.0)
    assert balance_summary()["escrow"] == pytest.approx(0.0)
    assert balance_summary()["total"] == pytest.approx(initial_total)
    assert balance_summary()["reconcile"]["unbalanced_events"] == []


def test_concurrent_same_key_budget_race_and_insufficient_cash(economy_env, monkeypatch):
    env = economy_env
    _make_players(["user:p1", "user:p2"])
    _force(monkeypatch, price="5", first=6, interval=12, batches=1, fee_ratio="0.25")
    initial_total = balance_summary()["total"]
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-RACE")
    deliver(svc, root_id, "user:bob", sender="user:alice")

    # A. Same idempotency key from two threads: one promotion/reservation.
    def accept_same():
        with env.use_room():
            return news_promotion.accept_promotion(
                root_id, "user:alice", recipient_ids=["user:p1"], request_key="race-key", now=at(0)
            )

    results, errors = _pair(accept_same, accept_same)
    assert errors == [None, None]
    assert results[0]["promotion_id"] == results[1]["promotion_id"]
    assert sorted(bool(r.get("replayed")) for r in results) == [False, True]
    assert count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 1
    assert cash("user:alice") == pytest.approx(99995.0)
    assert count_rows("SELECT COUNT(*) FROM news_economy_promotion_batches") == 1

    # B. Two natural opportunities race for a one-block suppression budget.
    card2, root2 = create_root_news(svc, owner="user:alice", text="ROOT-NAT-RACE")
    deliver(svc, root2, "user:bob", sender="user:alice")
    supp = news_suppression.accept_suppression(
        "user:bob", target_variant_id=root2, scope="VERSION", budget_cash=5.0, ttl_seconds=60, now=at(5)
    )

    def natural(edge, user):
        with env.use_room():
            return news_suppression.pre_send_check(
                channel="NATURAL", opportunity_id=edge, variant_id=root2, root_variant_id=root2,
                source_group=card2, actor_id="user:alice", to_user=user,
                dedupe_key=f"natural:{edge}", now=at(6),
            )

    nat_results, nat_errors = _pair(lambda: natural("race-edge-a", "user:p1"), lambda: natural("race-edge-b", "user:p2"))
    assert nat_errors == [None, None]
    assert sorted(bool(r["suppressed"]) for r in nat_results) == [False, True]
    assert sum(int(r["cost_cents"]) for r in nat_results) == 500
    supp_public = news_suppression.get_suppression(supp["suppression_id"], actor_id="user:bob")
    assert supp_public["spent_cents"] == 500 and supp_public["remaining_cents"] == 0
    assert supp_public["blocked_count"] == 1
    assert cash("user:bob") == pytest.approx(99995.0)
    assert count_rows("SELECT COUNT(*) FROM news_economy_decisions") == 2

    # C. Only one of two different promotions can reserve the last 5 cash.
    poor = "user:poor"
    create_account(poor, owner_type="user", initial_cash=5.0)
    news_db.create_user(poor)
    card3, root3 = create_root_news(svc, owner="user:alice", text="ROOT-POOR")
    deliver(svc, root3, poor, sender="user:alice")

    def poor_accept(key):
        with env.use_room():
            return news_promotion.accept_promotion(
                root3, poor, recipient_ids=["user:p1"], request_key=key, now=at(10)
            )

    poor_results, poor_errors = _pair(lambda: poor_accept("poor-a"), lambda: poor_accept("poor-b"))
    successes = [r for r in poor_results if r is not None]
    failures = [e for e in poor_errors if e is not None]
    assert len(successes) == 1 and len(failures) == 1
    assert isinstance(failures[0], NewsEconomyError) and failures[0].code == "INSUFFICIENT_CASH"
    assert cash(poor) == pytest.approx(0.0)
    assert count_rows("SELECT COUNT(*) FROM news_economy_promotions WHERE actor_id = ?", (poor,)) == 1
    # One failed attempt must leave no partial promotion/opportunity/batch rows.
    assert count_rows(
        "SELECT COUNT(*) FROM news_economy_opportunities WHERE recipient_id = 'user:p1' AND promotion_id IN "
        "(SELECT promotion_id FROM news_economy_promotions WHERE actor_id = ?)", (poor,)
    ) == 1

    summary = balance_summary()
    assert summary["total"] == pytest.approx(initial_total + 5.0)  # + poor's 5 funding
    assert summary["reconcile"]["unbalanced_events"] == []
    assert summary["escrow"] == pytest.approx(10.0)  # Alice's first 5 + poor's 5 not yet due/sent
    assert cash("user:alice") == pytest.approx(99995.0)
    assert cash("user:bob") == pytest.approx(99995.0)


def test_failure_retry_rollback_and_partial_delivery_refund(economy_env, monkeypatch):
    env = economy_env
    _make_players(["user:p1", "user:p2", "user:p3", "user:p4"])
    _force(monkeypatch, price="5", first=6, interval=12, batches=1, fee_ratio="0.25")
    initial_total = balance_summary()["total"]
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-FAIL")
    promo = _accept(env, root_id, ["user:p1", "user:p2"], now=at(0))
    promo_id = promo["promotion_id"]

    # A. Transient unexpected failure mid-batch rolls back every delivery,
    # decision and settlement; the queue can retry the same batch safely.
    real_deliver = news_promotion_settle.deliver_targeted_recipient
    calls = {"n": 0}

    def flaky(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated transient crash")
        return real_deliver(**kwargs)

    monkeypatch.setattr(news_promotion_settle, "deliver_targeted_recipient", flaky)
    with pytest.raises(RuntimeError):
        news_promotion.handle_promotion_batch_task(
            {"payload": {"promotion_id": promo_id, "batch_index": 0}}, now=at(6)
        )
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 0
    assert count_rows("SELECT COUNT(*) FROM news_delivery_receipts WHERE variant_id = ?", (root_id,)) == 0
    assert count_rows("SELECT COUNT(*) FROM news_economy_decisions WHERE promotion_id = ?", (promo_id,)) == 0
    batch_after_fail = econ_db.get_batch_row(promo_id, 0)
    assert batch_after_fail["status"] == "PENDING" and int(batch_after_fail["sent_count"]) == 0
    assert econ_db.get_promotion_row(promo_id)["status"] == "ACTIVE"
    assert cash("user:alice") == pytest.approx(99990.0)
    assert balance_summary()["escrow"] == pytest.approx(10.0)
    assert balance_summary()["revenue"] == pytest.approx(0.0)
    assert balance_summary()["total"] == pytest.approx(initial_total)

    retry = news_promotion.handle_promotion_batch_task(
        {"payload": {"promotion_id": promo_id, "batch_index": 0}}, now=at(7)
    )
    assert retry["status"] == "DONE" and retry["sent_count"] == 2 and retry["failed_count"] == 0
    assert cash("user:alice") == pytest.approx(99990.0)
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 2
    assert balance_summary()["revenue"] == pytest.approx(10.0)
    assert balance_summary()["escrow"] == pytest.approx(0.0)
    assert balance_summary()["total"] == pytest.approx(initial_total)

    # B. One recipient's business delivery refusal (ValueError) is never
    # charged; the reserved slot is refunded and the other recipient is sent.
    card2, root2 = create_root_news(svc, owner="user:alice", text="ROOT-PARTIAL")
    promo2 = _accept(env, root2, ["user:p3", "user:p4"], now=at(10))
    promo2_id = promo2["promotion_id"]
    assert cash("user:alice") == pytest.approx(99980.0)  # another 10 reserved

    def refuse_p3(**kwargs):
        if kwargs.get("user_id") == "user:p3":
            raise ValueError("simulated recipient refusal")
        return real_deliver(**kwargs)

    monkeypatch.setattr(news_promotion_settle, "deliver_targeted_recipient", refuse_p3)
    partial = news_promotion.handle_promotion_batch_task(
        {"payload": {"promotion_id": promo2_id, "batch_index": 0}}, now=at(16)
    )
    assert partial["status"] == "DONE"
    assert partial["sent_count"] == 1 and partial["failed_count"] == 1 and partial["blocked_count"] == 0
    assert partial["delivery_cost_cents"] == 500 and partial["refunded_cents"] == 500
    assert partial["channel_fee_cents"] == 0 and partial["suppression_paid_cents"] == 0
    final2 = news_promotion.get_promotion(promo2_id, actor_id="user:alice")
    assert final2["status"] == "COMPLETED"
    assert final2["outlay_cents"] == 500 and final2["refunded_cents"] == 500
    assert cash("user:alice") == pytest.approx(99985.0)  # 100000 - 10 (promo1) - 5 (promo2 sent)
    # p3 refused: no delivery/receipt; p4 delivered exactly once.
    assert count_rows(
        "SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'user:p3'", (root2,)
    ) == 0
    assert count_rows(
        "SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ? AND to_player_id = 'user:p4'", (root2,)
    ) == 1
    assert count_rows(
        "SELECT COUNT(*) FROM news_delivery_receipts WHERE plan_id = ? AND user_id = 'user:p4'",
        (f"econ-promo:{promo2_id}",),
    ) == 1
    assert count_rows(
        "SELECT COUNT(*) FROM news_delivery_receipts WHERE plan_id = ? AND user_id = 'user:p3'",
        (f"econ-promo:{promo2_id}",),
    ) == 0
    failed_opp = env.get_connection().execute(
        "SELECT status, reason, refunded_cents FROM news_economy_opportunities "
        "WHERE promotion_id = ? AND recipient_id = 'user:p3'", (promo2_id,)
    ).fetchone()
    assert dict(failed_opp) == {"status": "FAILED", "reason": "DELIVERY_FAILED", "refunded_cents": 500}
    # Replaying the completed batch changes nothing.
    replay = news_promotion.handle_promotion_batch_task(
        {"payload": {"promotion_id": promo2_id, "batch_index": 0}}, now=at(17)
    )
    assert replay["status"] == "DONE" and replay["already_done"] is True
    assert cash("user:alice") == pytest.approx(99985.0)
    summary = balance_summary()
    assert summary["escrow"] == pytest.approx(0.0)
    assert summary["revenue"] == pytest.approx(15.0)
    assert summary["total"] == pytest.approx(initial_total)
    assert summary["reconcile"]["unbalanced_events"] == []


def test_poor_coalition_vs_rich_budget_no_class_discount(economy_env, monkeypatch):
    env = economy_env
    _make_players(["user:p1", "user:p2", "user:p3", "user:p4", "user:p5", "user:p6"])
    _force(monkeypatch, price="5", first=6, interval=12, batches=1, fee_ratio="0.25")
    for name, amount in (("user:low1", 5.0), ("user:low2", 5.0), ("user:rich", 1000.0)):
        create_account(name, owner_type="user", initial_cash=amount)
        news_db.create_user(name)
    initial_total = balance_summary()["total"]
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-CLASS")
    for buyer in ("user:low1", "user:low2", "user:rich"):
        deliver(svc, root_id, buyer, sender="user:alice")  # each may read the exact target
    promo = _accept(env, root_id, ["user:p1", "user:p2", "user:p3", "user:p4", "user:p5", "user:p6"], now=at(0))
    promo_id = promo["promotion_id"]

    # Two low-cash players pool 5 each; the rich player buys 20.  Same unit
    # price, no class/caste discount, acceptance order decides consumption.
    low1 = news_suppression.accept_suppression(
        "user:low1", target_variant_id=root_id, scope="VERSION", budget_cash=5.0, ttl_seconds=60, now=at(1)
    )
    low2 = news_suppression.accept_suppression(
        "user:low2", target_variant_id=root_id, scope="VERSION", budget_cash=5.0, ttl_seconds=60, now=at(2)
    )
    rich = news_suppression.accept_suppression(
        "user:rich", target_variant_id=root_id, scope="VERSION", budget_cash=20.0, ttl_seconds=60, now=at(3)
    )
    for supp, expected_reserved in ((low1, 500), (low2, 500), (rich, 2000)):
        assert supp["unit_price_cents"] == 500 and supp["reserved_cents"] == expected_reserved
        assert supp["max_blocks_estimate"] == expected_reserved // 500
    assert cash("user:low1") == pytest.approx(0.0)
    assert cash("user:low2") == pytest.approx(0.0)
    assert cash("user:rich") == pytest.approx(980.0)

    result = send_due(env, at(6))
    assert result["blocked_count"] == 6 and result["sent_count"] == 0
    # Low players got exactly one block each for their 5; rich got four for 20.
    for buyer, supp_id, expected_blocks in (
        ("user:low1", low1["suppression_id"], 1),
        ("user:low2", low2["suppression_id"], 1),
        ("user:rich", rich["suppression_id"], 4),
    ):
        public = news_suppression.get_suppression(supp_id, actor_id=buyer)
        assert public["blocked_count"] == expected_blocks
        assert public["spent_cents"] == expected_blocks * 500
        assert public["remaining_cents"] == 0
        assert public["unit_price_cents"] == 500
    final = news_promotion.get_promotion(promo_id, actor_id="user:alice")
    assert final["status"] == "COMPLETED"
    assert final["sent_count"] == 0
    assert final["blocked_count"] == 6
    assert final["channel_fee_cents"] == 750
    assert final["refunded_cents"] == 2250
    assert final["outlay_cents"] == 750
    assert cash("user:alice") == pytest.approx(100000.0 - 7.50)
    summary = balance_summary()
    assert summary["escrow"] == pytest.approx(0.0)
    assert summary["revenue"] == pytest.approx((3000 + 750) / 100.0)  # suppression 30 + channel fee 7.50
    assert summary["total"] == pytest.approx(initial_total)
    assert summary["reconcile"]["unbalanced_events"] == []


def test_timed_news_time_queue_drives_batches_and_suppression_release(economy_env, monkeypatch):
    """Production-shaped path: acceptance enqueues NEWS_PROMOTION_BATCH /
    NEWS_ECONOMY_RELEASE tasks; news_time.process_due_tasks executes them."""
    from ifrontier.services import news_time

    env = economy_env
    _make_players(["user:p1", "user:p2"])
    _force(monkeypatch, price="5", first=6, interval=12, batches=2, fee_ratio="0.25")
    initial_total = balance_summary()["total"]
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-TIMED")
    deliver(svc, root_id, "user:bob", sender="user:alice")
    handlers = {
        **news_promotion.TIME_TASK_HANDLERS,
        **news_suppression.TIME_TASK_HANDLERS,
    }
    assert "NEWS_PROMOTION_BATCH" in news_promotion.TIME_TASK_HANDLERS
    assert "NEWS_ECONOMY_RELEASE" in news_suppression.TIME_TASK_HANDLERS

    promo = _accept(env, root_id, ["user:p1", "user:p2"], now=at(0), key="timed-promo")
    promo_id = promo["promotion_id"]
    tasks = env.get_connection().execute(
        "SELECT kind, status, due_at, payload_json FROM news_time_tasks WHERE correlation_id = ? ORDER BY due_at",
        (promo_id,),
    ).fetchall()
    assert [t["kind"] for t in tasks] == ["NEWS_PROMOTION_BATCH", "NEWS_PROMOTION_BATCH"]
    assert [t["status"] for t in tasks] == ["PENDING", "PENDING"]
    assert [t["due_at"] for t in tasks] == [at(6).isoformat(), at(18).isoformat()]
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 1  # Bob only

    # Before due: no task runs.
    early = news_time.process_due_tasks(now=at(5), handlers=handlers)
    assert early["completed"] == 0
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 1

    # At t+6: batch 1 task runs through time-core; real delivery + settlement.
    due1 = news_time.process_due_tasks(now=at(6), handlers=handlers)
    assert due1["completed"] >= 1
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 2
    batch0 = econ_db.get_batch_row(promo_id, 0)
    assert batch0["status"] == "DONE" and int(batch0["sent_count"]) == 1
    assert econ_db.get_batch_row(promo_id, 1)["status"] == "PENDING"
    assert cash("user:alice") == pytest.approx(99990.0)
    # Replaying the same due time is idempotent (no completed task reruns).
    replay = news_time.process_due_tasks(now=at(6), handlers=handlers)
    assert replay["completed"] == 0
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 2

    # At t+18: batch 2 runs; promotion completes through the real queue.
    due2 = news_time.process_due_tasks(now=at(18), handlers=handlers)
    assert due2["completed"] >= 1
    final = news_promotion.get_promotion(promo_id, actor_id="user:alice")
    assert final["status"] == "COMPLETED" and final["sent_count"] == 2
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 3
    task_statuses = [
        t["status"]
        for t in env.get_connection().execute(
            "SELECT status FROM news_time_tasks WHERE correlation_id = ? ORDER BY due_at", (promo_id,)
        ).fetchall()
    ]
    assert task_statuses == ["DONE", "DONE"]

    # Suppression release: acceptance enqueues NEWS_ECONOMY_RELEASE at expiry;
    # time-core fires it; unused escrow is refunded exactly once.
    supp = news_suppression.accept_suppression(
        "user:bob", target_variant_id=root_id, scope="VERSION", budget_cash=5.0, ttl_seconds=5, now=at(20)
    )
    release_tasks = env.get_connection().execute(
        "SELECT kind, status, due_at FROM news_time_tasks WHERE correlation_id = ?",
        (supp["suppression_id"],),
    ).fetchall()
    assert len(release_tasks) == 1
    assert release_tasks[0]["kind"] == "NEWS_ECONOMY_RELEASE"
    assert release_tasks[0]["status"] == "PENDING" and release_tasks[0]["due_at"] == at(25).isoformat()
    assert cash("user:bob") == pytest.approx(99995.0)
    pre = news_time.process_due_tasks(now=at(24), handlers=handlers)
    assert pre["completed"] == 0
    assert cash("user:bob") == pytest.approx(99995.0)
    rel = news_time.process_due_tasks(now=at(25), handlers=handlers)
    assert rel["completed"] >= 1
    assert cash("user:bob") == pytest.approx(100000.0)
    assert news_suppression.get_suppression(supp["suppression_id"], actor_id="user:bob", now=at(25))["status"] == "RELEASED"
    again = news_time.process_due_tasks(now=at(25), handlers=handlers)
    assert again["completed"] == 0
    assert cash("user:bob") == pytest.approx(100000.0)
    release_status = env.get_connection().execute(
        "SELECT status FROM news_time_tasks WHERE correlation_id = ?",
        (supp["suppression_id"],),
    ).fetchone()["status"]
    assert release_status == "DONE"

    summary = balance_summary()
    assert summary["escrow"] == pytest.approx(0.0)
    assert summary["revenue"] == pytest.approx(10.0)
    assert summary["total"] == pytest.approx(initial_total)
    assert summary["reconcile"]["unbalanced_events"] == []
