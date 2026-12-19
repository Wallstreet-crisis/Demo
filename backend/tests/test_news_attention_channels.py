"""Design 28 M1/M2 acceptance: bounded receiver attention and channel convergence."""
from __future__ import annotations

import random
from dataclasses import replace

import pytest

from news_time_legacy import assert_timing_mode
from news_time_support import t, timed_news_room

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_flow as flow_db
from ifrontier.services import news_promotion, news_suppression, news_time
from ifrontier.services.commonbot_emergency import CommonBotEmergencyRunner
from ifrontier.services.market_analytics import get_market_trends
from market_reaction_support import cohort

BOT_A = "bot:ret:1"
BOT_B = "bot:ret:2"


def _forward(h, actor: str, variant: str, targets, key: str):
    resp = h.env.request(
        "POST",
        "/news/forward",
        room=h.room,
        actor=actor,
        headers={"Idempotency-Key": key},
        json={"variant_id": variant, "to_player_ids": list(targets), "request_key": key},
        expect=200,
    )
    return resp.json()


def _configure_m3(monkeypatch, *, first_delay: int = 6) -> None:
    monkeypatch.setenv("IF_NEWS_PROMOTION_PRICE_PER_DELIVERY", "5")
    monkeypatch.setenv("IF_NEWS_PROMOTE_FIRST_DELAY_MIN", str(first_delay))
    monkeypatch.setenv("IF_NEWS_PROMOTE_FIRST_DELAY_MAX", str(first_delay))
    monkeypatch.setenv("IF_NEWS_PROMOTE_BATCH_INTERVAL_MIN", "12")
    monkeypatch.setenv("IF_NEWS_PROMOTE_BATCH_INTERVAL_MAX", "12")
    monkeypatch.setenv("IF_NEWS_PROMOTE_BATCHES", "1")
    news_time.register_handler("NEWS_PROMOTION_BATCH", news_promotion.handle_promotion_batch_task)
    news_time.register_handler("NEWS_ECONOMY_RELEASE", news_suppression.handle_economy_release_task)


def _promote(h, actor: str, variant: str, targets, key: str):
    quote = h.env.request(
        "POST",
        "/news/economy/promotions/quote",
        room=h.room,
        actor=actor,
        json={"variant_id": variant, "recipient_ids": list(targets)},
    ).json()
    return h.env.request(
        "POST",
        "/news/economy/promotions",
        room=h.room,
        actor=actor,
        headers={"Idempotency-Key": key},
        json={"variant_id": variant, "recipient_ids": list(targets), "quote_id": quote["quote_id"]},
    ).json()


def test_stranger_forward_enters_bounded_reading_cycle_not_urgent(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    random.seed(20261219)
    h = timed_news_room("attn-stranger", players={"alice": 100_000.0, "host": 100_000.0}, clock=t(0))
    _card, variant = h.create_material(
        actor="alice",
        at=t(0),
        symbol="BLUEGOLD",
        text="BREAKING: BLUEGOLD 主干线路中断，兑付暂停，市场预期恶化。",
        direction="DOWN",
    )
    _forward(h, "user:alice", variant, [BOT_A, BOT_B], "stranger-1")
    h.set_clock(t(6))
    h.tick_at(t(6), limit=200)
    assert len(h.query("SELECT 1 FROM news_deliveries WHERE variant_id = ?", (variant,))) == 2
    # No urgent reaction/task at delivery: only one bounded reading cycle per bot.
    assert h.reaction_tasks() == []
    cycles = h.tasks(kind="NEWS_ATTENTION_CYCLE")
    assert len(cycles) == 2 and all(c["status"] == "PENDING" for c in cycles)
    assert all(c["due_at"] == t(16).isoformat() for c in cycles)
    assert h.bot_orders() == []

    h.set_clock(t(16))
    h.tick_at(t(16), limit=200)
    cycles = h.tasks(kind="NEWS_ATTENTION_CYCLE")
    assert len(cycles) == 2 and all(c["status"] == "DONE" for c in cycles)
    reaction = h.reaction_tasks()
    assert len(reaction) == 2
    assert all(x["status"] == "PENDING" for x in reaction)
    # Judgments are delayed after reading, not at the stranger's delivery instant.
    assert all(x["due_at"] > t(16).isoformat() for x in reaction)
    for account in (BOT_A, BOT_B):
        with h.env.room_scope(h.room):
            receipt = flow_db.get_receipt(account, variant)
        assert receipt and receipt["first_read_at"] == t(16).isoformat()
        assert not receipt.get("first_judged_at")

    h.set_clock(t(70))
    h.tick_at(t(70), limit=200)
    assert all(x["status"] == "DONE" for x in h.reaction_tasks())
    # These two retail cohorts may legitimately HOLD on this headline; the
    # acceptance point is that judgment happened only after the bounded read,
    # not that every bot must trade.
    for account in (BOT_A, BOT_B):
        with h.env.room_scope(h.room):
            receipt = flow_db.get_receipt(account, variant)
        assert receipt and receipt["first_judged_at"]
    # Sender still pays nothing for private sharing; that is legitimate, but it
    # no longer buys urgent reaction or an extra attention draw.
    assert h.cash("user:alice") == pytest.approx(100_000.0)


def test_limited_attention_reads_at_most_groups_max_and_requeues_rest(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    monkeypatch.setenv("IF_NEWS_ATTENTION_GROUPS_MIN", "1")
    monkeypatch.setenv("IF_NEWS_ATTENTION_GROUPS_MAX", "2")
    random.seed(20261219)
    h = timed_news_room("attn-limit", players={"alice": 100_000.0, "host": 100_000.0}, clock=t(0))
    variants = []
    for i in range(5):
        _card, variant = h.create_material(
            actor="alice",
            at=t(0),
            symbol="BLUEGOLD",
            text=f"BREAKING {i}: BLUEGOLD 主干线路中断，兑付暂停。",
            direction="DOWN",
        )
        variants.append(variant)
        _forward(h, "user:alice", variant, [BOT_A], f"limit-{i}")
    h.set_clock(t(6))
    h.tick_at(t(6), limit=200)
    assert len(h.query("SELECT 1 FROM news_deliveries WHERE to_player_id = ?", (BOT_A,))) == 5
    cycles = h.tasks(kind="NEWS_ATTENTION_CYCLE")
    assert len(cycles) == 1, "repeated deliveries must share one receiver cycle, not create one per message"
    assert cycles[0]["due_at"] == t(16).isoformat()
    assert h.reaction_tasks() == []

    # First cycle reads at most 2 groups, leaves 3 unread, schedules one next cycle.
    h.set_clock(t(16))
    h.tick_at(t(16), limit=200)
    cycle_rows = h.tasks(kind="NEWS_ATTENTION_CYCLE")
    done1 = [c for c in cycle_rows if c["status"] == "DONE"]
    pending1 = [c for c in cycle_rows if c["status"] == "PENDING"]
    assert len(done1) == 1 and len(done1[0]["result"]["read_variants"]) == 2
    assert done1[0]["result"]["remaining_candidates"] == 3
    assert len(pending1) == 1 and pending1[0]["due_at"] == t(26).isoformat()
    assert len(h.reaction_tasks()) == 2

    # Second cycle reads 2 more; third reads the last 1.
    h.set_clock(t(26))
    h.tick_at(t(26), limit=200)
    done2 = [c for c in h.tasks(kind="NEWS_ATTENTION_CYCLE") if c["status"] == "DONE"]
    assert len(done2) == 2 and len(done2[-1]["result"]["read_variants"]) == 2
    h.set_clock(t(36))
    h.tick_at(t(36), limit=200)
    all_cycles = h.tasks(kind="NEWS_ATTENTION_CYCLE")
    assert len(all_cycles) == 3 and all(c["status"] == "DONE" for c in all_cycles)
    assert len(all_cycles[-1]["result"]["read_variants"]) == 1
    assert all_cycles[-1]["result"]["remaining_candidates"] == 0
    assert len(h.reaction_tasks()) == 5


def test_repeated_stranger_copies_do_not_add_cycles_or_reaction_tasks(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    random.seed(20261219)
    h = timed_news_room("attn-repeat", players={"alice": 100_000.0, "host": 100_000.0}, clock=t(0))
    _card, variant = h.create_material(
        actor="alice", at=t(0), symbol="BLUEGOLD", text="BREAKING: BLUEGOLD 兑付暂停。", direction="DOWN"
    )
    for i in range(5):
        _forward(h, "user:alice", variant, [BOT_A], f"repeat-{i}")
    h.set_clock(t(6))
    h.tick_at(t(6), limit=200)
    assert len(h.tasks(kind="NEWS_ATTENTION_CYCLE")) == 1
    assert h.reaction_tasks() == []
    h.set_clock(t(16))
    h.tick_at(t(16), limit=200)
    assert len(h.tasks(kind="NEWS_ATTENTION_CYCLE")) == 1
    reaction = h.reaction_tasks()
    assert len(reaction) == 1
    # A second copy after the version was read/judged must not re-open a cycle.
    h.set_clock(t(70))
    h.tick_at(t(70), limit=200)
    _forward(h, "user:alice", variant, [BOT_A], "repeat-after-done")
    h.set_clock(t(76))
    h.tick_at(t(76), limit=200)
    assert len(h.tasks(kind="NEWS_ATTENTION_CYCLE")) == 1
    assert len(h.reaction_tasks()) == 1


def test_followed_sender_forward_is_active_not_stranger_candidate(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    random.seed(20261219)
    h = timed_news_room("attn-follow", players={"alice": 100_000.0, "host": 100_000.0}, clock=t(0))
    with h.env.room_scope(h.room):
        news_db.create_user("user:alice")
        news_db.follow(BOT_A, "user:alice")
    _card, variant = h.create_material(
        actor="alice", at=t(0), symbol="BLUEGOLD", text="BREAKING: BLUEGOLD 兑付暂停。", direction="DOWN"
    )
    _forward(h, "user:alice", variant, [BOT_A], "followed-1")
    h.set_clock(t(6))
    h.tick_at(t(6), limit=200)
    # Subscriber exposure is active: normal delayed judgment is scheduled;
    # no stranger reading cycle is needed.
    assert h.tasks(kind="NEWS_ATTENTION_CYCLE") == []
    reaction = h.reaction_tasks()
    assert len(reaction) == 1 and reaction[0]["status"] == "PENDING"
    assert reaction[0]["payload"]["delivery_reason"] == "MANUAL_FORWARD"
    assert reaction[0]["due_at"] > t(6).isoformat()


def test_paid_exposure_after_unread_private_is_not_swallowed(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    monkeypatch.setenv("IF_NEWS_BOT_REACTION_DELAY_MIN", "12")
    monkeypatch.setenv("IF_NEWS_BOT_REACTION_DELAY_MAX", "12")
    _configure_m3(monkeypatch, first_delay=6)
    random.seed(20261219)
    h = timed_news_room("attn-paid-after-private", players={"alice": 100_000.0, "host": 100_000.0}, clock=t(0))
    _card, variant = h.create_material(
        actor="alice",
        at=t(0),
        symbol="BLUEGOLD",
        text="BREAKING: BLUEGOLD 主干线路中断，兑付暂停，市场预期恶化。",
        direction="DOWN",
    )
    # t=0: stranger private submission (delivers at 6, read cycle at 16).
    _forward(h, "user:alice", variant, [BOT_A], "paid-private-1")
    # t=0: another player pays to promote the exact same version to the same bot;
    # first paid batch is due at 6, before the stranger reading cycle runs.
    accepted = _promote(h, "user:alice", variant, [BOT_A], "paid-after-private-promo")
    assert accepted.get("promotion_id")
    h.set_clock(t(6))
    h.tick_at(t(6), limit=200)
    receipts = h.query(
        "SELECT d.delivery_reason FROM news_deliveries d WHERE d.variant_id = ? AND d.to_player_id = ? ORDER BY d.rowid",
        (variant, BOT_A),
    )
    assert "PAID_PROMOTION" in [r["delivery_reason"] for r in receipts]
    # Paid exposure must have an effective judgment task even though the first
    # receipt was the stranger's unread private copy.
    reaction = h.reaction_tasks(variant_id=variant)
    assert len(reaction) == 1, [(x["kind"], x["status"], x["due_at"]) for x in reaction]
    assert reaction[0]["payload"]["delivery_reason"] == "PAID_PROMOTION"
    assert reaction[0]["due_at"] == t(18).isoformat()
    with h.env.room_scope(h.room):
        receipt = flow_db.get_receipt(BOT_A, variant)
    assert receipt and receipt["first_exposure_kind"] == "PAID_EXPOSURE"
    # The pending stranger reading cycle may still read the material, but it
    # must not create a second judgment task for the same account+version.
    h.set_clock(t(16))
    h.tick_at(t(16), limit=200)
    assert len(h.reaction_tasks(variant_id=variant)) == 1
    h.set_clock(t(60))
    h.tick_at(t(60), limit=200)
    assert len(h.reaction_tasks(variant_id=variant)) == 1
    assert h.reaction_tasks(variant_id=variant)[0]["status"] == "DONE"


def test_paid_repeat_after_judgment_does_not_retrigger_urgent_reaction(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    monkeypatch.setenv("IF_NEWS_BOT_REACTION_DELAY_MIN", "12")
    monkeypatch.setenv("IF_NEWS_BOT_REACTION_DELAY_MAX", "12")
    _configure_m3(monkeypatch, first_delay=6)
    random.seed(20261219)
    h = timed_news_room("attn-paid-repeat", players={"alice": 100_000.0, "host": 100_000.0}, clock=t(0))
    _card, variant = h.create_material(
        actor="alice",
        at=t(0),
        symbol="BLUEGOLD",
        text="BREAKING: BLUEGOLD 主干线路中断，兑付暂停，市场预期恶化。",
        direction="DOWN",
    )
    _forward(h, "user:alice", variant, [BOT_A], "judged-private-1")
    h.set_clock(t(6))
    h.tick_at(t(6), limit=200)
    h.set_clock(t(16))
    h.tick_at(t(16), limit=200)
    assert len(h.reaction_tasks(variant_id=variant)) == 1
    h.set_clock(t(70))
    h.tick_at(t(70), limit=200)
    with h.env.room_scope(h.room):
        receipt = flow_db.get_receipt(BOT_A, variant)
    assert receipt and receipt["first_judged_at"]
    # Now pay to promote the exact same already-judged version to the same bot.
    _promote(h, "user:alice", variant, [BOT_A], "paid-after-judged")
    h.set_clock(t(76))
    h.tick_at(t(76), limit=200)
    reaction = h.reaction_tasks(variant_id=variant)
    assert len(reaction) == 1, "repeated paid exposure of a judged version must not re-trigger urgent judgment"
    assert reaction[0]["status"] == "DONE"
    # The new paid delivery itself still exists (the player paid for an exposure),
    # but it bought no second emergency decision.
    paid = h.query(
        "SELECT COUNT(*) AS c FROM news_deliveries WHERE variant_id = ? AND to_player_id = ? AND delivery_reason = 'PAID_PROMOTION'",
        (variant, BOT_A),
    )
    assert paid[0]["c"] >= 1


def test_default_cohort_conflict_strategies_are_deterministic_and_distinct(timed_news_room, monkeypatch):
    """M2.3: first-arrival, latest-arrival and conflict-hold cohorts disagree on
    the same conflicting material without LLM calls or hidden truth."""
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    monkeypatch.setenv("IF_NEWS_BOT_REACTION_DELAY_MIN", "12")
    monkeypatch.setenv("IF_NEWS_BOT_REACTION_DELAY_MAX", "12")
    random.seed(20261219)
    h = timed_news_room(
        "attn-styles",
        players={"alice": 200_000.0, "host": 100_000.0},
        clock=t(0),
    )
    engine = h.engine
    runner = CommonBotEmergencyRunner(
        news=engine.news_service,
        event_store=engine.event_store,
        market_data_provider=lambda symbols: get_market_trends(symbols=symbols),
        cohorts=[
            replace(cohort("hold", "bot:ret:1", persona="retail", judgment_mode="follow"), conflict_hold=True, attention_style="conflict_hold"),
            replace(
                cohort("first", "bot:inst:1", persona="institution", judgment_mode="follow", rumor_sensitivity=0.65, risk_appetite=1.15),
                conflict_hold=True,
                attention_style="first_arrival",
            ),
            replace(
                cohort("latest", "bot:inst:2", persona="institution", judgment_mode="follow", rumor_sensitivity=0.7, risk_appetite=0.7),
                conflict_hold=True,
                attention_style="latest_arrival",
            ),
        ],
    )
    engine.commonbot_emergency_runner = runner
    engine.news_tick_engine._commonbot_emergency_runner = runner
    from ifrontier.app import api as api_module

    monkeypatch.setattr(api_module, "_commonbot_emergency_runner", runner)
    card, first = h.create_material(
        actor="host",
        at=t(0),
        symbol="BLUEGOLD",
        text="BREAKING: BLUEGOLD 主干线路中断，兑付暂停，市场预期恶化。",
        direction="DOWN",
    )
    h.http_broadcast(first)
    h.set_clock(t(5))
    second = h.create_variant(
        card,
        actor="host",
        at=t(5),
        parent_variant_id=first,
        text="BREAKING: BLUEGOLD 主干线路正常，兑付正常，市场预期改善。",
        direction="UP",
    )
    h.http_broadcast(second)
    # t=17: both versions are visible; the first judgment runs for v1 (due 12)
    # and v2 (due 17).
    for at in (12, 17, 30):
        h.set_clock(t(at))
        h.tick_at(t(at), limit=300)
    by_account: dict[str, list[dict]] = {}
    for order in h.bot_orders():
        by_account.setdefault(order["account_id"], []).append(order)
    # Conflict-hold cohort stays flat; first-arrival follows the first (DOWN)
    # version; latest-arrival follows the newest (UP) version.
    assert by_account.get("bot:ret:1", []) == []
    first_orders = by_account.get("bot:inst:1", [])
    latest_orders = by_account.get("bot:inst:2", [])
    assert first_orders and all(o["side"] == "SELL" for o in first_orders)
    assert latest_orders and all(o["side"] == "BUY" for o in latest_orders)
