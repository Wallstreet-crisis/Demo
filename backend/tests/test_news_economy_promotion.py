"""M3 cash promotion: flat pricing, batched delivery, escrow settlement."""

from __future__ import annotations

from datetime import datetime, timedelta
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
    follow,
    send_due,
    set_economy_env,
    use_default_economy_env,
)
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_delivery as nd_db
from ifrontier.infra.sqlite import news_economy as econ_db
from ifrontier.infra.sqlite.ledger import create_account
from ifrontier.services import news_promotion


def at(seconds: float):
    return DEFAULT_NOW + timedelta(seconds=float(seconds))


def _make_players(names=("user:p1", "user:p2", "user:p3", "user:p4", "user:p5", "user:p6"), cash_value=1000.0):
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


def _force_exact_delays(monkeypatch, *, price="5", first=6, interval=12, batches=3, fee_ratio=None):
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


def test_quote_accept_and_three_batches_settle_real_deliveries(economy_env, monkeypatch):
    env = economy_env
    _make_players()
    _force_exact_delays(monkeypatch, price="5", first=6, interval=12, batches=3)
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-TEXT")
    recipients = ["user:p1", "user:p2", "user:p3", "user:p4", "user:p5", "user:p6"]
    before_cash = cash("user:alice")
    before_total = balance_summary()

    quote = news_promotion.quote_promotion(
        root_id, "user:alice", recipient_ids=recipients, now=env.now()
    )
    assert quote["kind"] == "PROMOTION"
    assert quote["price_per_delivery_cash"] == 5.0
    assert quote["price_per_delivery_cents"] == 500
    assert quote["depth_surcharge"] is False
    assert quote["recipient_count"] == 6
    assert quote["reserved_cash"] == 30.0
    assert quote["batch_count"] == 3
    assert [b["recipient_count"] for b in quote["batches"]] == [2, 2, 2]
    assert [b["due_at"] for b in quote["batches"]] == [
        (DEFAULT_NOW + timedelta(seconds=6)).isoformat(),
        (DEFAULT_NOW + timedelta(seconds=18)).isoformat(),
        (DEFAULT_NOW + timedelta(seconds=30)).isoformat(),
    ]
    # Quoting never moves money.
    assert cash("user:alice") == before_cash
    assert balance_summary()["escrow"] == 0.0

    accepted = news_promotion.accept_promotion(
        root_id,
        "user:alice",
        recipient_ids=recipients,
        quote_id=quote["quote_id"],
        request_key=f"accept-{uuid4()}",
        now=env.now(),
    )
    promo_id = accepted["promotion_id"]
    assert accepted["batch_count"] == 3
    assert accepted["status"] == "ACTIVE"
    assert accepted["reserved_cents"] == 3000
    assert cash("user:alice") == pytest.approx(before_cash - 30.0)
    mid = balance_summary()
    assert mid["escrow"] == pytest.approx(30.0)
    assert mid["revenue"] == 0.0
    # No delivery exists until the due batch handler runs.
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 0
    assert count_rows("SELECT COUNT(*) FROM news_delivery_receipts WHERE variant_id = ?", (root_id,)) == 0

    # Not due yet: one second before the first batch sends nothing.
    before_due = send_due(env, env.now() + timedelta(seconds=5))
    assert before_due["processed"] == 0
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 0
    assert cash("user:alice") == pytest.approx(before_cash - 30.0)

    # Batch 1 at t+6: exactly 2 real deliveries, settled from the reservation.
    b1 = send_due(env, env.now() + timedelta(seconds=6))
    assert b1["processed"] == 1 and b1["sent_count"] == 2
    assert b1["delivery_cost_cents"] == 1000
    assert cash("user:alice") == pytest.approx(before_cash - 30.0)
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 2
    # Calling the same batch again (restart/replay) is idempotent.
    replay = news_promotion.handle_promotion_batch_task(
        {"payload": {"promotion_id": promo_id, "batch_index": 0}}, now=env.now() + timedelta(seconds=7)
    )
    assert replay["status"] == "DONE" and replay["already_done"] is True
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 2
    assert cash("user:alice") == pytest.approx(before_cash - 30.0)

    # Batch 2 at t+18, batch 3 at t+30.
    b2 = send_due(env, env.now() + timedelta(seconds=18))
    assert b2["processed"] == 1 and b2["sent_count"] == 2
    assert b2["delivery_cost_cents"] == 1000
    assert cash("user:alice") == pytest.approx(before_cash - 30.0)
    b3 = send_due(env, env.now() + timedelta(seconds=30))
    assert b3["processed"] == 1 and b3["sent_count"] == 2
    assert b3["delivery_cost_cents"] == 1000
    assert cash("user:alice") == pytest.approx(before_cash - 30.0)

    final = news_promotion.get_promotion(promo_id, actor_id="user:alice")
    assert final["status"] == "COMPLETED"
    assert final["sent_count"] == 6 and final["blocked_count"] == 0 and final["failed_count"] == 0
    assert final["reserved_cents"] == 3000
    assert final["spent_cents"] == 3000
    assert final["channel_fee_cents"] == 0 and final["refunded_cents"] == 0
    assert final["outlay_cents"] == 3000
    assert final["remaining_escrow_cents"] == 0
    assert [b["status"] for b in final["batches"]] == ["DONE", "DONE", "DONE"]
    # Real unified deliveries + receipts, no recipient list in the public view.
    assert count_rows("SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ?", (root_id,)) == 6
    assert count_rows(
        "SELECT COUNT(*) FROM news_delivery_receipts WHERE variant_id = ? AND plan_id = ?",
        (root_id, f"econ-promo:{promo_id}"),
    ) == 6
    assert count_rows(
        "SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ? AND delivery_reason = 'PAID_PROMOTION'",
        (root_id,),
    ) == 6
    assert "user:p1" not in str(final) and "recipient_ids" not in final
    assert "batch-0" not in str(final)
    # Exactly the six recipients received this promotion, each once.
    recipients_in_db = [
        r["to_player_id"]
        for r in env.get_connection().execute(
            "SELECT to_player_id FROM news_deliveries WHERE variant_id = ? ORDER BY to_player_id", (root_id,)
        ).fetchall()
    ]
    assert recipients_in_db == sorted(recipients)
    assert all(
        count_rows(
            "SELECT COUNT(*) FROM news_deliveries WHERE variant_id = ? AND to_player_id = ?",
            (root_id, r),
        ) == 1
        for r in recipients
    )
    after = balance_summary()
    assert after["escrow"] == pytest.approx(0.0)
    assert after["revenue"] == pytest.approx(30.0)
    assert after["total"] == pytest.approx(before_total["total"])
    assert after["player_cash"] == pytest.approx(before_total["player_cash"] - 30.0)
    assert after["reconcile"]["unbalanced_events"] == []


def test_price_arms_2_5_10_flat_without_depth_surcharge(economy_env, monkeypatch):
    env = economy_env
    _make_players()
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-TEXT")
    # Deep rewrite chain: promotion price must not include any depth surcharge.
    depth_id = root_id
    for i in range(3):
        depth_id, _ = svc.mutate_variant(
            parent_variant_id=depth_id,
            editor_id="user:alice",
            new_text=f"ROOT-TEXT-{i}",
        )
    assert int(news_db.get_variant(depth_id)["mutation_depth"]) == 3
    before_cash = cash("user:alice")
    for price, expected in (("2", 2.0), ("5", 5.0), ("10", 10.0)):
        _force_exact_delays(monkeypatch, price=price, first=6, interval=12, batches=1)
        quote = news_promotion.quote_promotion(
            depth_id, "user:alice", recipient_ids=["user:p1"], now=env.now()
        )
        assert quote["price_per_delivery_cash"] == expected
        assert quote["reserved_cash"] == expected
        assert quote["depth_surcharge"] is False
        accepted = news_promotion.accept_promotion(
            depth_id,
            "user:alice",
            recipient_ids=["user:p1"],
            request_key=f"arm-{price}-{uuid4()}",
            now=env.now(),
        )
        assert accepted["price_per_delivery_cash"] == expected
        assert accepted["reserved_cents"] == int(expected * 100)
        assert accepted["outlay_cents"] == 0
        sent = send_due(env, env.now() + timedelta(seconds=6))
        assert sent["sent_count"] == 1
        assert cash("user:alice") == pytest.approx(before_cash - expected)
        before_cash = cash("user:alice")
    # Old /news/propagate baseline env is separate and preserved; new path did
    # not read the 500/1.0 names.
    assert news_promotion.PRICE_ENV == "IF_NEWS_PROMOTION_PRICE_PER_DELIVERY"
    assert "IF_NEWS_PROPAGATE_CASH_PER_DELIVERY" != news_promotion.PRICE_ENV


def test_audience_modes_use_existing_relations_or_explicit_only(economy_env, monkeypatch):
    env = economy_env
    _make_players(["user:p1", "user:p2", "user:p3", "user:p4"])
    _force(monkeypatch, price="5", first=6, interval=12, batches=1)
    follow("user:p1", "user:alice")
    follow("user:p2", "user:alice")
    follow("user:alice", "user:p3")
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-AUDIENCE")
    before = cash("user:alice")

    # Required recipient names never appear in quote/accept outputs.
    q_follow = news_promotion.quote_promotion(
        root_id, "user:alice", audience={"mode": "followers", "limit": 1}, now=env.now()
    )
    assert q_follow["audience_mode"] == "followers" and q_follow["recipient_count"] == 1
    assert "user:p1" not in str(q_follow) and "user:p2" not in str(q_follow)

    accept_specs = [
        ("followers-1", dict(audience={"mode": "followers", "limit": 1}), ["user:p1"]),
        ("following-1", dict(audience="following"), ["user:p3"]),
        ("relations", dict(audience="relations"), ["user:p1", "user:p2", "user:p3"]),
        ("explicit-1", dict(recipient_ids=["user:p4"], audience="explicit"), ["user:p4"]),
    ]
    promos: dict[str, str] = {}
    for key, kwargs, expected in accept_specs:
        accepted = news_promotion.accept_promotion(
            root_id, "user:alice", request_key=key, **{**kwargs, "now": env.now()}
        )
        assert accepted["reserved_cents"] == 500 * len(expected)
        assert "user:p1" not in str(accepted) and "user:p" not in str(accepted)
        promos[key] = accepted["promotion_id"]

    result = send_due(env, at(6))
    assert result["sent_count"] == 6
    for key, _kwargs, expected in accept_specs:
        recipients = [
            r["user_id"]
            for r in env.get_connection().execute(
                "SELECT user_id FROM news_delivery_receipts WHERE plan_id = ? ORDER BY user_id",
                (f"econ-promo:{promos[key]}",),
            ).fetchall()
        ]
        assert recipients == expected, (key, recipients)
    # p4 (no follow relation) only receives the explicit promotion, never a
    # relation/auto audience; the sender never receives their own promotion.
    p4_plans = [
        r["plan_id"]
        for r in env.get_connection().execute(
            "SELECT plan_id FROM news_delivery_receipts WHERE user_id = 'user:p4'"
        ).fetchall()
    ]
    assert p4_plans == [f"econ-promo:{promos['explicit-1']}"]
    assert count_rows(
        "SELECT COUNT(*) FROM news_delivery_receipts WHERE user_id = 'user:alice'"
    ) == 0
    assert cash("user:alice") == pytest.approx(before - 30.0)

    # Empty relation graph: no all-user fallback, generic error, no reservation.
    create_account("user:newbie", owner_type="user", initial_cash=1000.0)
    news_db.create_user("user:newbie")
    _card2, root2 = create_root_news(svc, owner="user:newbie", text="ROOT-NO-FOLLOWERS")
    for kwargs in (dict(audience="followers"), dict(audience="following"), dict(audience="relations")):
        with pytest.raises(Exception) as exc:
            news_promotion.accept_promotion(
                root2, "user:newbie", request_key=f"no-rel-{uuid4()}", now=at(10), **kwargs
            )
        assert getattr(exc.value, "code", "") == "NO_QUALIFIED_RECIPIENTS"
    assert cash("user:newbie") == 1000.0
    # Explicit unknown recipient: generic refusal, no existence oracle detail.
    with pytest.raises(Exception) as exc:
        news_promotion.quote_promotion(
            root_id, "user:alice", recipient_ids=["user:ghost"], now=at(10)
        )
    assert getattr(exc.value, "code", "") == "RECIPIENT_UNAVAILABLE"
    assert "ghost" not in str(exc.value) and "ghost" not in getattr(exc.value, "detail", "")
    # A rejected request does not create a quote/request/promotion or reserve cash.
    assert cash("user:alice") == pytest.approx(before - 30.0)


def test_promotion_price_has_no_class_or_caste_discount(economy_env, monkeypatch):
    env = economy_env
    _make_players(["user:p1"])
    _force(monkeypatch, price="5", first=6, interval=12, batches=1)
    for actor, amount in (("user:low", 100.0), ("user:high", 10000.0)):
        create_account(actor, owner_type="user", initial_cash=amount)
        news_db.create_user(actor)
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-NOCLASS")
    for actor in ("user:low", "user:high"):
        deliver(svc, root_id, actor, sender="user:alice")  # both may read the exact version
    for actor, before in (("user:low", 100.0), ("user:high", 10000.0)):
        quote = news_promotion.quote_promotion(
            root_id, actor, recipient_ids=["user:p1"], now=env.now()
        )
        assert quote["price_per_delivery_cents"] == 500 and quote["reserved_cents"] == 500
        accepted = news_promotion.accept_promotion(
            root_id, actor, recipient_ids=["user:p1"], quote_id=quote["quote_id"],
            request_key=f"class-{actor}", now=env.now(),
        )
        assert accepted["price_per_delivery_cents"] == 500 and accepted["reserved_cents"] == 500
        assert accepted["depth_surcharge"] is False
        assert cash(actor) == pytest.approx(before - 5.0)


def test_default_economy_env_uses_5_three_batches_and_design_delay_ranges(economy_env, monkeypatch):
    env = economy_env
    use_default_economy_env(monkeypatch)
    _make_players()
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-DEFAULTS")
    recipients = ["user:p1", "user:p2", "user:p3", "user:p4", "user:p5", "user:p6"]
    quote = news_promotion.quote_promotion(root_id, "user:alice", recipient_ids=recipients, now=env.now())
    assert quote["price_per_delivery_cents"] == 500  # code default 5 cash
    assert quote["batch_count"] == 3
    assert [b["recipient_count"] for b in quote["batches"]] == [2, 2, 2]
    t0 = env.now()
    b0 = datetime.fromisoformat(quote["batches"][0]["due_at"])
    b1 = datetime.fromisoformat(quote["batches"][1]["due_at"])
    b2 = datetime.fromisoformat(quote["batches"][2]["due_at"])
    assert 6 <= (b0 - t0).total_seconds() <= 10
    assert 12 <= (b1 - b0).total_seconds() <= 20
    assert 12 <= (b2 - b1).total_seconds() <= 20
    accepted = news_promotion.accept_promotion(
        root_id,
        "user:alice",
        recipient_ids=recipients,
        quote_id=quote["quote_id"],
        request_key="defaults-promo",
        now=env.now(),
    )
    assert accepted["price_per_delivery_cents"] == 500
    assert accepted["reserved_cents"] == 3000
    assert [b["due_at"] for b in accepted["batches"]] == [b["due_at"] for b in quote["batches"]]
    assert cash("user:alice") == pytest.approx(100000.0 - 30.0)


def test_invalid_m3_config_refuses_without_writes(economy_env, monkeypatch):
    env = economy_env
    _make_players(["user:p1", "user:p2"])
    use_default_economy_env(monkeypatch)
    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-BADCFG")
    before_cash = cash("user:alice")
    cases = [
        {"IF_NEWS_PROMOTION_PRICE_PER_DELIVERY": "abc"},
        {"IF_NEWS_PROMOTION_PRICE_PER_DELIVERY": "0"},
        {"IF_NEWS_PROMOTION_PRICE_PER_DELIVERY": "-2"},
        {"IF_NEWS_PROMOTION_PRICE_PER_DELIVERY": "NaN"},
        {"IF_NEWS_PROMOTION_PRICE_PER_DELIVERY": "inf"},
        {"IF_NEWS_PROMOTION_PRICE_PER_DELIVERY": "1e12"},
        {"IF_NEWS_SUPPRESSION_BLOCKED_PROMO_FEE_RATIO": "-0.1"},
        {"IF_NEWS_SUPPRESSION_BLOCKED_PROMO_FEE_RATIO": "1.1"},
        {"IF_NEWS_SUPPRESSION_BLOCKED_PROMO_FEE_RATIO": "NaN"},
        {"IF_NEWS_PROMOTE_FIRST_DELAY_MIN": "12", "IF_NEWS_PROMOTE_FIRST_DELAY_MAX": "6"},
        {"IF_NEWS_PROMOTE_BATCH_INTERVAL_MIN": "20", "IF_NEWS_PROMOTE_BATCH_INTERVAL_MAX": "12"},
        {"IF_NEWS_PROMOTE_FIRST_DELAY_MIN": "-1"},
        {"IF_NEWS_PROMOTE_BATCH_INTERVAL_MIN": "abc"},
        {"IF_NEWS_PROMOTE_BATCHES": "0"},
        {"IF_NEWS_PROMOTE_BATCHES": "11"},
        {"IF_NEWS_PROMOTE_BATCHES": "abc"},
        {"IF_NEWS_PROMOTE_MAX_RECIPIENTS": "0"},
        {"IF_NEWS_PROMOTE_MAX_RECIPIENTS": "1001"},
        {"IF_NEWS_PROMOTE_MAX_RECIPIENTS": "abc"},
    ]
    for patch in cases:
        use_default_economy_env(monkeypatch)
        for key, value in patch.items():
            monkeypatch.setenv(key, value)
        with pytest.raises(Exception) as exc:
            news_promotion.quote_promotion(
                root_id, "user:alice", recipient_ids=["user:p1"], now=env.now()
            )
        assert getattr(exc.value, "status_code", None) == 500, patch
        assert getattr(exc.value, "code", "") == "ECONOMY_CONFIG_INVALID", patch
        with pytest.raises(Exception) as exc2:
            news_promotion.accept_promotion(
                root_id, "user:alice", recipient_ids=["user:p1"], request_key=f"bad-{len(patch)}-{next(iter(patch))}", now=env.now()
            )
        assert getattr(exc2.value, "code", "") == "ECONOMY_CONFIG_INVALID", patch
        assert cash("user:alice") == pytest.approx(before_cash)
        assert count_rows("SELECT COUNT(*) FROM news_economy_promotions") == 0
        assert count_rows("SELECT COUNT(*) FROM news_economy_requests") == 0
        assert count_rows("SELECT COUNT(*) FROM news_economy_quotes") == 0
    use_default_economy_env(monkeypatch)


def test_cold_room_first_promotion_bootstraps_delivery_schema(economy_env, monkeypatch):
    """Regression (balance-lab formal probe): a room initialized without
    ``news_delivery.ensure_schema()`` must still succeed when the very first
    action is a paid promotion; the batch transaction itself cannot run DDL."""
    env = economy_env
    _make_players(["user:p1", "user:p2"])
    _force(monkeypatch, price="5", first=6, interval=12, batches=1)
    conn = env.get_connection()
    for table in ("news_delivery_receipts", "news_delivery_steps", "news_delivery_plans"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    conn.commit()
    nd_db._READY_CACHE.clear()
    assert [
        r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'news_delivery_%'"
        ).fetchall()
    ] == []

    svc = env.service()
    card_id, root_id = create_root_news(svc, owner="user:alice", text="ROOT-COLD-PROMO")
    accepted = news_promotion.accept_promotion(
        root_id, "user:alice", recipient_ids=["user:p1", "user:p2"],
        request_key="cold-promo", now=env.now(),
    )
    assert accepted["reserved_cents"] == 1000
    result = send_due(env, at(6))
    assert result["sent_count"] == 2
    receipts = env.get_connection().execute(
        "SELECT user_id FROM news_delivery_receipts WHERE plan_id = ? ORDER BY user_id",
        (f"econ-promo:{accepted['promotion_id']}",),
    ).fetchall()
    assert [r["user_id"] for r in receipts] == ["user:p1", "user:p2"]
    assert cash("user:alice") == pytest.approx(99990.0)
