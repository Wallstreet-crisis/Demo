"""Design 21 §十: trusted system guidance and real robot/market-maker reactions.

Zero network / zero model calls.  Every test runs on a per-test SQLite room,
through the production Studio-package -> frozen room snapshot -> scenario tick
-> trusted variant/guidance issuance -> delivery boundary -> cheap bot or
market-maker rules -> real order book / matching engine path.
"""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Any, Dict, List

import pytest


@pytest.fixture(autouse=True)
def _legacy_news_timing(monkeypatch):
    from news_time_legacy import pin_legacy

    pin_legacy(monkeypatch)

from market_reaction_support import (
    EPOCH,
    WorldEnv,
    card,
    cohort,
    count,
    deliver,
    guidance_remaining,
    in_room,
    iso,
    latest_trace,
    list_issuances,
    make_account,
    make_engine,
    make_runner,
    orders_for,
    package,
    prepare_room,
    public_observation,
    query,
    react_delivery,
    run_tick,
    setup_market,
    t,
    trades_for,
    variant_for_card,
)
from world_template_support import world_env  # noqa: F401  (pytest fixture)

from ifrontier.infra.sqlite import news as news_db
from ifrontier.services import market_maker as market_maker_module
from ifrontier.services import market_reaction_trace as trace_service
from ifrontier.services import system_guidance as guidance_service
from ifrontier.services import world_template_room as room_store
from ifrontier.services.market_maker import MarketMaker, MarketMakerConfig
from ifrontier.services.matching import submit_limit_order
from ifrontier.services.news import NewsService


BAD_NEWS_TEXT = "AAA 工厂发生事故，生产线停产，供应中断。"
MM_NEWS_TEXT = "海缆主干中断，港口停运，运维人员已到场。"


@pytest.fixture(autouse=True)
def _no_model_calls(monkeypatch) -> List[Dict[str, Any]]:
    """This round's reactions are deterministic cheap rules; fail on any LLM call."""
    calls: List[Dict[str, Any]] = []

    def _forbidden(**kwargs: Any):
        calls.append(dict(kwargs))
        raise AssertionError("LLM must not be called by this round's reactions")

    monkeypatch.setattr(
        "ifrontier.services.commonbot._llm_decide_from_news", _forbidden
    )
    yield calls
    assert calls == []


# ---------------------------------------------------------------------------
# Pure validation: no price/fill/truth fields can ride on the guidance channel
# ---------------------------------------------------------------------------


def test_guidance_schema_rejects_price_fill_direction_truth_and_bad_bounds() -> None:
    valid, errors = guidance_service.parse_system_guidance(
        {
            "id": "ok",
            "targets": [
                {
                    "role": "market_maker",
                    "decision": "widen_spread",
                    "symbols": ["AAA"],
                    "spread_multiplier": 2.5,
                    "size_multiplier": 0.4,
                    "rounds": 2,
                    "ttl_seconds": 120,
                    "note": "widen for two rounds",
                },
                {
                    "role": "retail",
                    "decision": "wrong_symbol",
                    "target_symbol": "BBB",
                    "size_multiplier": 1.5,
                    "ttl_seconds": 120,
                },
            ],
        }
    )
    assert errors == []
    assert [target.decision for target in valid] == ["widen_spread", "wrong_symbol"]
    assert valid[0].role == "market_maker" and valid[0].rounds == 2
    assert valid[1].target_symbol == "BBB"

    # A card/config may never directly set a fill price, a guaranteed fill,
    # hidden truth, direction or a writer risk roll.
    for forbidden in (
        "price",
        "fill_price",
        "guaranteed_fill",
        "truth_payload",
        "direction",
        "risk_roll",
        "future_plot",
    ):
        targets, errs = guidance_service.parse_system_guidance(
            {
                "id": "bad",
                "targets": [
                    {"role": "retail", "decision": "chase", forbidden: "x"}
                ],
            }
        )
        assert targets == [], forbidden
        assert any("unsupported field" in err for err in errs), (forbidden, errs)

    # Unknown top-level fields and out-of-range multipliers are rejected too.
    targets, errs = guidance_service.parse_system_guidance({"id": "x", "targets": [], "fill": 1})
    assert targets == [] and errs
    targets, errs = guidance_service.parse_system_guidance(
        {"id": "x", "targets": [{"role": "market_maker", "spread_multiplier": 50}]}
    )
    assert targets == [] and any("within" in err for err in errs)
    targets, errs = guidance_service.parse_system_guidance(
        {"id": "x", "targets": [{"role": "retail", "decision": "chase", "rounds": 5}]}
    )
    assert targets == [] and any("rounds" in err for err in errs)
    targets, errs = guidance_service.parse_system_guidance(
        {"id": "x", "targets": [{"role": "retail", "decision": "wrong_symbol"}]}
    )
    assert targets == [] and any("target_symbol" in err for err in errs)


# ---------------------------------------------------------------------------
# End-to-end: wrong-symbol chase, fill, once-only, rewrite/copy, reload, forgery
# ---------------------------------------------------------------------------


def test_system_guidance_wrong_symbol_fill_once_only_and_player_copies(world_env: WorldEnv) -> None:
    wrong_symbol_guidance = {
        "id": "wrong-symbol-1",
        "targets": [
            {
                "role": "retail",
                "decision": "wrong_symbol",
                "target_symbol": "BBB",
                "size_multiplier": 1.5,
                "ttl_seconds": 600,
                "note": "散户误把 AAA 的消息当成同名公司 BBB 的利好/利空",
            }
        ],
    }
    plan = {
        "plan_id": "plan:wrong-symbol",
        "story_key": "wrong-symbol",
        "steps": [
            {
                "step_id": "tip-to-ret-a",
                "version": "success",
                "channel": "private",
                "targets": {
                    "candidates": [
                        {"source": "users", "ids": ["bot:ret:5"]}
                    ],
                    "quota": 1,
                    "seed": "wrong-symbol",
                },
                "delivery_reason": "INTELLIGENCE:tip",
                "delay_seconds": 0,
                "effective_delay_seconds": 0,
            }
        ],
    }
    pkg = package(
        [
            card(
                "notice",
                text=BAD_NEWS_TEXT,
                symbols=["AAA"],
                guidance=wrong_symbol_guidance,
                delivery_plan=plan,
                schedule_offset=10,
            )
        ]
    )
    room, card_map = prepare_room(world_env, pkg, label="wrong-symbol")
    setup_market(room)
    notice_card = card_map["notice"]

    # Accounts: three retail bots (each with AAA+BBB positions), a liquidity
    # provider with resting bids for both symbols.
    for idx in (5, 6, 7):
        make_account(
            room,
            f"bot:ret:{idx}",
            cash=100_000.0,
            positions={"AAA": 50.0, "BBB": 50.0},
            owner_type="bot",
            news_user=True,
        )
    make_account(room, "user:buyer", cash=500_000.0)
    make_account(room, "user:alice", cash=100_000.0, news_user=True)
    with in_room(room):
        submit_limit_order(
            account_id="user:buyer", symbol="AAA", side="BUY", price=10.0, quantity=300.0
        )
        submit_limit_order(
            account_id="user:buyer", symbol="BBB", side="BUY", price=20.0, quantity=300.0
        )

    cohorts = [
        cohort("ret_a", "bot:ret:5"),
        cohort("ret_b", "bot:ret:6"),
        cohort("ret_c", "bot:ret:7"),
    ]
    store, news, runner = make_runner(cohorts)
    engine_store, engine_news, engine = make_engine(runner=runner)

    # T=10: Studio card is issued from the frozen room snapshot; the authored
    # private step delivers the exact runtime variant to ret_a; guidance is
    # bound at issue time and applied once by ret_a.
    run_tick(engine, room, t(10))
    variant_id = variant_for_card(room, notice_card)
    issuances = list_issuances(room, variant_id=variant_id)
    assert len(issuances) == 1
    assert issuances[0]["guidance_id"] == "wrong-symbol-1"
    assert issuances[0]["role"] == "retail"
    assert issuances[0]["card_id"] == notice_card
    assert issuances[0]["max_rounds"] == 1
    assert issuances[0]["snapshot_package_hash"]
    audit = query(
        room,
        "SELECT event_type, payload_json FROM events WHERE event_type = ?",
        (guidance_service.GUIDANCE_ISSUED_EVENT,),
    )
    assert len(audit) == 1
    audit_payload = json.loads(audit[0]["payload_json"])
    assert audit_payload["variant_id"] == variant_id
    assert "target_price" not in audit_payload and "truth" not in json.dumps(audit_payload)

    # ret_a acted on the wrong symbol BBB (not the card symbol AAA) and filled
    # against the real resting bid at 20.0.
    bbb_trades = trades_for(room, "BBB")
    assert bbb_trades, "wrong-symbol guided order did not fill on BBB"
    buyer_bbb = query(
        room,
        "SELECT price, quantity FROM market_trades WHERE symbol = 'BBB' AND quantity > 0",
    )
    assert any(abs(float(row["price"]) - 20.0) < 1e-9 for row in buyer_bbb)
    assert count(
        room,
        "SELECT COUNT(*) FROM orders WHERE account_id = 'bot:ret:5' AND symbol = 'AAA'",
    ) == 0  # no ordinary AAA order on the guided reaction
    assert count(
        room,
        "SELECT COUNT(*) FROM orders WHERE account_id = 'bot:ret:5' AND symbol = 'BBB'",
    ) >= 1

    trace_a = latest_trace(room, account_id="bot:ret:5", variant_id=variant_id)
    assert trace_a is not None
    assert trace_a["role"] == "trader" and trace_a["noticed"] is True
    assert trace_a["guidance_id"] == "wrong-symbol-1"
    assert trace_a["outcome"] == "FILLED"
    decision_a = trace_a["judgment"]["decisions"][0]
    assert decision_a["action"] == "SELL"
    assert decision_a["symbol"] == "BBB"
    assert decision_a["signal_symbol"] == "AAA"
    assert decision_a["guidance_applied"] is True
    assert any(m.get("type") == "system_guidance" for m in trace_a["materials"])
    visible_material = next(m for m in trace_a["materials"] if m.get("type") == "visible_news")
    assert visible_material["text"] == BAD_NEWS_TEXT
    assert trace_a["fills"], "trace must record the real fill"
    assert any(
        f.get("sell_account_id") == "bot:ret:5" and f.get("symbol") == "BBB"
        for f in trace_a["fills"]
    )
    blob = json.dumps(trace_a, ensure_ascii=False, default=str)
    assert "truth_payload" not in blob and "risk_roll" not in blob

    # Same source/delivery to the same bot cannot double-trigger the once-only
    # reaction: the second delivery falls back to the ordinary rule (AAA),
    # and the wrong-symbol BBB order count stays exactly one.
    bbb_orders_after_first = count(
        room,
        "SELECT COUNT(*) FROM orders WHERE account_id = 'bot:ret:5' AND symbol = 'BBB'",
    )
    second_event = deliver(
        news, room, variant_id, "bot:ret:5", from_actor_id="system",
        reason="PAID_PROMOTION", at=t(20),
    )
    react_delivery(runner, room, second_event)
    assert count(
        room,
        "SELECT COUNT(*) FROM orders WHERE account_id = 'bot:ret:5' AND symbol = 'BBB'",
    ) == bbb_orders_after_first
    assert count(
        room,
        "SELECT COUNT(*) FROM orders WHERE account_id = 'bot:ret:5' AND symbol = 'AAA'",
    ) >= 1
    trace_a2 = latest_trace(room, account_id="bot:ret:5", variant_id=variant_id)
    assert trace_a2 is not None and trace_a2["trace_id"] != trace_a["trace_id"]
    assert trace_a2["guidance_id"] == ""
    assert trace_a2["judgment"]["decisions"][0]["guidance_applied"] is False
    assert trace_a2["judgment"]["decisions"][0]["symbol"] == "AAA"
    assert any(
        f.get("code") == "ONCE_ONLY_ALREADY_USED" for f in trace_a2["failures"]
    )
    assert trace_a2["extra"]["guidance"]["skipped"][0]["reason"] == "ONCE_ONLY_ALREADY_USED"

    # A player rewrite (different variant, depth 1) does not inherit guidance,
    # but its visible claim still reaches ordinary readers: ret_b sells AAA.
    deliver(news, room, variant_id, "user:alice", from_actor_id="system", at=t(25))
    with in_room(room):
        child_variant, _ = news.mutate_variant(
            parent_variant_id=variant_id,
            editor_id="user:alice",
            new_text="AAA 工厂发生事故，生产线停产，供应中断！",
            visible_claim={
                "impact_map": {"AAA": "DOWN"},
                "claim_text": "作者主张：AAA 停产看空",
                "ttl_seconds": 900,
            },
            now=t(30),
        )
    assert list_issuances(room, variant_id=child_variant) == []
    child_event = deliver(
        news, room, child_variant, "bot:ret:6", from_actor_id="user:alice",
        reason="FORWARD", at=t(31),
    )
    react_delivery(runner, room, child_event)
    trace_b = latest_trace(room, account_id="bot:ret:6", variant_id=child_variant)
    assert trace_b is not None and trace_b["noticed"] is True
    assert trace_b["guidance_id"] == ""
    assert trace_b["judgment"]["decisions"][0]["symbol"] == "AAA"
    assert trace_b["judgment"]["decisions"][0]["action"] == "SELL"
    assert trace_b["judgment"]["decisions"][0]["guidance_applied"] is False
    assert not any(m.get("type") == "system_guidance" for m in trace_b["materials"])
    assert trace_b["fills"], "player rewrite visible claim must still move the ordinary bot"
    assert count(
        room,
        "SELECT COUNT(*) FROM orders WHERE account_id = 'bot:ret:6' AND symbol = 'BBB'",
    ) == 0

    # Hand-copying the same words into a brand-new player card is likewise not
    # the trusted issuance; ret_c still reacts to the visible claim on AAA.
    with in_room(room):
        copy_card_id, _ = news.create_card(
            kind="RUMOR",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"note": "copied text"},
            symbols=["AAA"],
            tags=["copy"],
            actor_id="user:alice",
            now=t(35),
        )
        copy_variant, _ = news.emit_variant(
            card_id=copy_card_id,
            author_id="user:alice",
            text=BAD_NEWS_TEXT,
            visible_claim={
                "impact_map": {"AAA": "DOWN"},
                "claim_text": "作者主张：AAA 停产看空",
                "ttl_seconds": 900,
            },
            now=t(36),
        )
    assert list_issuances(room, variant_id=copy_variant) == []
    copy_event = deliver(
        news, room, copy_variant, "bot:ret:7", from_actor_id="user:alice",
        reason="FORWARD", at=t(37),
    )
    react_delivery(runner, room, copy_event)
    trace_c = latest_trace(room, account_id="bot:ret:7", variant_id=copy_variant)
    assert trace_c is not None
    assert trace_c["guidance_id"] == ""
    assert trace_c["judgment"]["decisions"][0]["symbol"] == "AAA"
    assert trace_c["judgment"]["decisions"][0]["guidance_applied"] is False
    assert trace_c["fills"]
    assert count(
        room,
        "SELECT COUNT(*) FROM orders WHERE account_id = 'bot:ret:7' AND symbol = 'BBB'",
    ) == 0

    # A forged player card carrying the same success_criteria.system_guidance
    # (even with actor_id="system" and a scenario-like id) is not in the frozen
    # room snapshot and cannot register guidance.
    with in_room(room):
        forged_card_id, _ = news.create_card(
            kind="MAJOR_EVENT",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"kind": "MAJOR_EVENT"},
            symbols=["AAA"],
            tags=["scenario"],
            actor_id="system",
            success_criteria={"system_guidance": wrong_symbol_guidance},
            scenario_id="scenario:forged",
            scheduled_at=t(50).isoformat(),
            now=t(45),
        )
        forged_variant, _ = news.emit_variant(
            card_id=forged_card_id,
            author_id="system",
            text="AAA 工厂发生事故，生产线停产。",
            now=t(46),
        )
        forged_card = news_db.get_main_card(forged_card_id)
        assert guidance_service.register_issued_guidance(
            card=forged_card, variant_id=forged_variant, issued_at=t(46)
        ) == []
    assert list_issuances(room, variant_id=forged_variant) == []

    # Reload safety: hot-reloading the snapshot with a *new* target symbol must
    # not rebind the already-issued variant, and the once-only state persists.
    changed_pkg = package(
        [
            card(
                "notice",
                text=BAD_NEWS_TEXT,
                symbols=["AAA"],
                guidance={
                    "id": "wrong-symbol-1",
                    "targets": [
                        {
                            "role": "retail",
                            "decision": "wrong_symbol",
                            "target_symbol": "CCC",
                            "size_multiplier": 1.5,
                            "ttl_seconds": 600,
                        }
                    ],
                },
                schedule_offset=10,
            )
        ]
    )
    room_store.reload_room_world_template(room, package=changed_pkg)
    reloaded = list_issuances(room, variant_id=variant_id)
    assert [row["issuance_id"] for row in reloaded] == [row["issuance_id"] for row in issuances]
    assert reloaded[0]["config"]["target_symbol"] == "BBB"
    assert guidance_remaining(room, reloaded[0], "bot:ret:5") == 0

    # Room scoping: a second room has no such issuance/state.
    room2, _ = prepare_room(world_env, changed_pkg, label="wrong-symbol-other")
    assert list_issuances(room2, variant_id=variant_id) == []
    with in_room(room):
        state = query(
            room,
            "SELECT * FROM system_guidance_state WHERE issuance_id = ?",
            (issuances[0]["issuance_id"],),
        )
    assert len(state) == 1 and int(state[0]["rounds_used"]) == 1


# ---------------------------------------------------------------------------
# End-to-end: risk/inventory-aware market maker, actual spread/qty/orders/fills
# ---------------------------------------------------------------------------


def test_market_maker_guidance_changes_real_spread_size_orders_fills_and_expires(
    world_env: WorldEnv, monkeypatch
) -> None:
    monkeypatch.setattr(market_maker_module, "BASELINE_CAPITAL", 1_000_000.0)
    mm_guidance = {
        "id": "harbor-mm",
        "targets": [
            {
                "role": "market_maker",
                "decision": "widen_spread",
                "symbols": ["AAA"],
                "spread_multiplier": 3.0,
                "size_multiplier": 0.4,
                "rounds": 2,
                "ttl_seconds": 300,
                "note": "系统公告：海缆故障，做市商扩大价差缩量两轮",
            }
        ],
    }
    plan = {
        "plan_id": "plan:mm-notice",
        "story_key": "mm-notice",
        "steps": [
            {
                "step_id": "public-announce",
                "version": "success",
                "channel": "broadcast",
                "delay_seconds": 0,
                "effective_delay_seconds": 0,
            }
        ],
    }
    pkg = package(
        [
            card(
                "notice",
                text=MM_NEWS_TEXT,
                symbols=["AAA"],
                guidance=mm_guidance,
                delivery_plan=plan,
                schedule_offset=10,
            )
        ]
    )
    room, card_map = prepare_room(world_env, pkg, label="mm-guidance")
    setup_market(room)
    notice_card = card_map["notice"]

    make_account(
        room,
        "mm:test",
        cash=1_000_000.0,
        positions={"AAA": 10_000.0, "BBB": 1_000.0},
        owner_type="market_maker",
    )
    make_account(room, "user:seller", cash=10_000.0, positions={"AAA": 500.0})
    make_account(room, "user:buyer", cash=200_000.0)

    _store, _news, engine = make_engine(runner=make_runner([])[2])
    mm = MarketMaker(cfg=MarketMakerConfig(account_id="mm:test", spread_pct=0.02, min_qty=1.0))

    with in_room(room):
        baseline_matches = mm.tick_once(now=t(5), record_trace=True)
    assert baseline_matches == []
    baseline_trace = latest_trace(
        room, account_id="mm:test", role=trace_service.ROLE_MARKET_MAKER
    )
    assert baseline_trace is not None
    assert baseline_trace["judgment"]["guidance_applied"] == []
    baseline_quotes = {q["symbol"]: q for q in baseline_trace["judgment"]["quotes"]}
    base_spread = float(baseline_quotes["AAA"]["base_spread"])
    base_qty = float(baseline_quotes["AAA"]["qty"])
    assert baseline_trace["orders"] and baseline_trace["fills"] == []
    baseline_orders = orders_for(room, "mm:test")
    assert {o["side"] for o in baseline_orders} == {"BUY", "SELL"}
    assert baseline_trace["judgment"]["quotes"][0]["guidance_issuance_ids"] == []

    # T=10: card issued from snapshot + delivery plan broadcasts it publicly.
    run_tick(engine, room, t(10))
    variant_id = variant_for_card(room, notice_card)
    assert list_issuances(room, variant_id=variant_id)
    assert public_observation(room, variant_id) is not None

    # Clear the baseline quotes, then rest a real seller under the guided bid.
    from ifrontier.infra.sqlite.orders import cancel_orders_by_account

    with in_room(room):
        cancel_orders_by_account("mm:test")
        submit_limit_order(
            account_id="user:seller", symbol="AAA", side="SELL", price=9.70, quantity=100.0
        )

    # Guided tick 1: AAA spread x3, size x0.4; MM bid crosses the resting seller.
    with in_room(room):
        matches1 = mm.tick_once(now=t(15), record_trace=True)
    assert matches1, "guided market-maker quote did not fill against the real book"
    trace1 = latest_trace(
        room, account_id="mm:test", role=trace_service.ROLE_MARKET_MAKER
    )
    assert trace1 is not None and trace1["trace_id"] != baseline_trace["trace_id"]
    assert trace1["guidance_id"] == "harbor-mm"
    assert trace1["noticed"] is True
    applied1 = trace1["judgment"]["guidance_applied"]
    assert applied1 and applied1[0]["decision"] == "widen_spread"
    quotes1 = {q["symbol"]: q for q in trace1["judgment"]["quotes"]}
    aaa1 = quotes1["AAA"]
    bbb1 = quotes1["BBB"]
    assert aaa1["effective_spread"] == pytest.approx(base_spread * 3.0, rel=1e-6)
    assert aaa1["effective_spread"] > base_spread
    assert aaa1["qty"] == pytest.approx(base_qty * 0.4, rel=1e-6)
    assert aaa1["qty"] < base_qty
    assert aaa1["spread_multiplier"] == pytest.approx(3.0)
    assert aaa1["size_multiplier"] == pytest.approx(0.4)
    assert bbb1["guidance_issuance_ids"] == []  # symbol scope respected
    assert trace1["fills"], "guided tick must record the real fill"
    fill1 = trace1["fills"][0]
    assert fill1["symbol"] == "AAA" and fill1["buy_account_id"] == "mm:test"
    assert fill1["price"] == pytest.approx(9.70)
    assert trace1["fills"][0]["event_id"] in {
        row["event_id"] for row in trades_for(room, "AAA")
    }
    # The actual resting orders carry the widened prices / shrunken sizes.
    guided_orders = orders_for(room, "mm:test")
    aaa_orders = [
        o for o in guided_orders
        if o["symbol"] == "AAA" and o["status"] != "CANCELLED"
    ]
    assert aaa_orders
    assert any(abs(float(o["price"]) - aaa1["bid_price"]) < 1e-6 for o in aaa_orders)
    assert any(abs(float(o["price"]) - aaa1["ask_price"]) < 1e-6 for o in aaa_orders)
    assert all(abs(float(o["quantity_remaining"]) - aaa1["qty"]) < 1e-6 or o["status"] == "FILLED" for o in aaa_orders)
    # Materials include the trusted guidance + visible card text, no hidden truth.
    assert any(m.get("type") == "system_guidance" for m in trace1["materials"])
    guidance_material = next(m for m in trace1["materials"] if m.get("type") == "system_guidance")
    assert guidance_material["visible_news"]["text"] == MM_NEWS_TEXT
    assert "truth_payload" not in json.dumps(trace1, ensure_ascii=False, default=str)
    assert trace1["extra"]["guidance"]["applied"] == [applied1[0]["issuance_id"]]

    # A buyer crosses the MM's resting guided ask: real fill outside the tick.
    # Cancel the unfilled remainder of the seller's order; the buyer should
    # meet the market maker's guided ask, not the seller's cheap ask.
    with in_room(room):
        cancel_orders_by_account("user:seller")
        from ifrontier.services.matching import submit_limit_order as _submit

        # Buy enough to hit the resting MM ask; the book has no other sells.
        # (The ask price is read from the traced quote rather than hard-coded.)
        _oid, buyer_matches = _submit(
            account_id="user:buyer", symbol="AAA", side="BUY",
            price=round(aaa1["ask_price"] + 0.05, 6), quantity=20.0,
        )
    assert buyer_matches, "buyer did not fill against the guided MM ask"
    assert any(
        m.executed_event.payload.get("sell_account_id") == "mm:test"
        for m in buyer_matches
    )
    with in_room(room):
        buyer_bid_rest = count(
            room,
            "SELECT COUNT(*) FROM orders WHERE account_id = 'user:buyer' "
            "AND symbol = 'AAA' AND side = 'BUY' AND status IN ('OPEN','PARTIAL_FILLED')",
        )
        assert buyer_bid_rest == 1  # residual buyer bid remains on the book

    # Guided tick 2: second (and last) round; residual buyer bid is crossed by
    # the fresh guided ask, so the market maker really fills both sides.
    with in_room(room):
        matches2 = mm.tick_once(now=t(20), record_trace=True)
        assert matches2
    trace2 = latest_trace(
        room, account_id="mm:test", role=trace_service.ROLE_MARKET_MAKER
    )
    assert trace2 is not None and trace2["trace_id"] != trace1["trace_id"]
    assert trace2["guidance_id"] == "harbor-mm"
    assert trace2["judgment"]["guidance_applied"]
    quotes2 = {q["symbol"]: q for q in trace2["judgment"]["quotes"]}
    assert quotes2["AAA"]["effective_spread"] > quotes2["AAA"]["base_spread"]
    assert quotes2["AAA"]["qty"] < base_qty  # size still shrunk relative to baseline formula
    assert trace2["fills"]
    assert any(f["sell_account_id"] == "mm:test" for f in trace2["fills"])
    assert trace2["extra"]["guidance"]["applied"]
    # Round budget: after two guided ticks the issuance is exhausted.
    status = query(
        room,
        "SELECT rounds_used FROM system_guidance_state WHERE issuance_id = ?",
        (applied1[0]["issuance_id"],),
    )
    assert status and int(status[0]["rounds_used"]) == 2

    # Clear remaining player orders so the next ticks only test MM quotes.
    with in_room(room):
        cancel_orders_by_account("user:buyer")
        cancel_orders_by_account("user:seller")

    # Tick 3 at T=25: guidance is exhausted -> back to ordinary risk-aware
    # quoting, with the reason recorded in the explanation.
    with in_room(room):
        mm.tick_once(now=t(25), record_trace=True)
    trace3 = latest_trace(
        room, account_id="mm:test", role=trace_service.ROLE_MARKET_MAKER
    )
    assert trace3 is not None
    assert trace3["judgment"]["guidance_applied"] == []
    assert any(
        skipped.get("reason") == "ROUNDS_EXHAUSTED"
        for skipped in trace3["extra"]["guidance"]["skipped"]
    )
    quotes3 = {q["symbol"]: q for q in trace3["judgment"]["quotes"]}
    assert quotes3["AAA"]["effective_spread"] == pytest.approx(
        quotes3["AAA"]["base_spread"], rel=1e-9
    )
    assert quotes3["AAA"]["qty"] == pytest.approx(
        max(
            (quotes3["AAA"]["target_position"] * 0.005 * 1.0),
            1.0,
        ),
        rel=1e-6,
    )

    # Tick 4 at T=400: the TTL (300s from issue at T=10) has expired.
    with in_room(room):
        mm.tick_once(now=t(400), record_trace=True)
    trace4 = latest_trace(
        room, account_id="mm:test", role=trace_service.ROLE_MARKET_MAKER
    )
    assert trace4 is not None
    assert trace4["judgment"]["guidance_applied"] == []
    assert any(
        skipped.get("reason") == "GUIDANCE_EXPIRED"
        for skipped in trace4["extra"]["guidance"]["skipped"]
    )
    quotes4 = {q["symbol"]: q for q in trace4["judgment"]["quotes"]}
    assert quotes4["AAA"]["effective_spread"] == pytest.approx(
        quotes4["AAA"]["base_spread"], rel=1e-9
    )


def test_market_maker_quotes_are_bounded_by_actual_cash_position_and_inventory(
    world_env: WorldEnv, monkeypatch
) -> None:
    monkeypatch.setattr(market_maker_module, "BASELINE_CAPITAL", 10_000.0)
    mm_guidance = {
        "id": "mm-bounds",
        "targets": [
            {
                "role": "market_maker",
                "decision": "widen_spread",
                "symbols": ["AAA"],
                "spread_multiplier": 2.0,
                "size_multiplier": 0.5,
                "rounds": 1,
                "ttl_seconds": 600,
            }
        ],
    }
    plan = {
        "plan_id": "plan:mm-bounds",
        "story_key": "mm-bounds",
        "steps": [
            {
                "step_id": "public-announce",
                "version": "success",
                "channel": "broadcast",
                "delay_seconds": 0,
                "effective_delay_seconds": 0,
            }
        ],
    }
    pkg = package(
        [
            card(
                "notice",
                text=MM_NEWS_TEXT,
                symbols=["AAA"],
                guidance=mm_guidance,
                delivery_plan=plan,
                schedule_offset=10,
            )
        ]
    )
    room, _ = prepare_room(world_env, pkg, label="mm-bounds")
    setup_market(room)
    # No cash at all, inventory only in AAA (and already above the 25% position
    # cap), zero BBB inventory.  Health = 7000/10000 = 0.70 -> NORMAL quoting.
    make_account(
        room,
        "mm:broke",
        cash=0.0,
        positions={"AAA": 700.0, "BBB": 0.0},
        owner_type="market_maker",
    )
    _store, _news, engine = make_engine(runner=make_runner([])[2])
    run_tick(engine, room, t(10))

    mm = MarketMaker(cfg=MarketMakerConfig(account_id="mm:broke", spread_pct=0.02, min_qty=0.1))
    with in_room(room):
        matches = mm.tick_once(now=t(15), record_trace=True)
    assert matches == []
    trace = latest_trace(
        room, account_id="mm:broke", role=trace_service.ROLE_MARKET_MAKER
    )
    assert trace is not None
    assert trace["noticed"] is True  # guidance was observed, even though bounds blocked buys
    assert trace["judgment"]["guidance_applied"]
    assert trace["fills"] == []
    codes = {failure.get("code") for failure in trace["failures"]}
    assert "CASH_RESERVE" in codes
    assert "POSITION_CAP" in codes
    assert "NO_INVENTORY" in codes
    # No buy order may exist without cash; only the bounded AAA sell is quoted.
    orders = orders_for(room, "mm:broke")
    assert orders
    assert all(o["side"] == "SELL" and o["symbol"] == "AAA" for o in orders)
    # The sell quantity is still bounded by actual AAA inventory (700 shares).
    assert all(float(o["quantity_remaining"]) <= 700.0 for o in orders)
    quotes = {q["symbol"]: q for q in trace["judgment"]["quotes"]}
    assert quotes["AAA"]["effective_spread"] > quotes["AAA"]["base_spread"]
    assert quotes["AAA"]["current_position"] == pytest.approx(700.0)
    assert quotes["BBB"]["current_position"] == pytest.approx(0.0)
    # No fabricated fill/trade for the cash-blocked side.
    assert count(
        room,
        "SELECT COUNT(*) FROM orders WHERE account_id = 'mm:broke' AND side = 'BUY'",
    ) == 0


def test_market_maker_private_audience_requires_real_delivery_to_role(
    world_env: WorldEnv, monkeypatch
) -> None:
    monkeypatch.setattr(market_maker_module, "BASELINE_CAPITAL", 1_000_000.0)
    mm_guidance = {
        "id": "mm-private",
        "targets": [
            {
                "role": "market_maker",
                "audience": "private",
                "decision": "widen_spread",
                "symbols": ["AAA"],
                "spread_multiplier": 4.0,
                "size_multiplier": 0.25,
                "rounds": 1,
                "ttl_seconds": 300,
            }
        ],
    }
    # Plan only tips a player; nothing is publicly broadcast and the market
    # maker account receives no delivery -> it has not observed the variant.
    plan = {
        "plan_id": "plan:mm-private",
        "story_key": "mm-private",
        "steps": [
            {
                "step_id": "tip-player",
                "version": "success",
                "channel": "private",
                "targets": {
                    "candidates": [{"source": "users", "ids": ["user:alice"]}],
                    "quota": 1,
                },
                "delivery_reason": "INTELLIGENCE:private-tip",
                "delay_seconds": 0,
                "effective_delay_seconds": 0,
            }
        ],
    }
    pkg = package(
        [
            card(
                "notice",
                text=MM_NEWS_TEXT,
                symbols=["AAA"],
                guidance=mm_guidance,
                delivery_plan=plan,
                schedule_offset=10,
            )
        ]
    )
    room, card_map = prepare_room(world_env, pkg, label="mm-private")
    setup_market(room)
    make_account(room, "user:alice", cash=100_000.0, news_user=True)
    make_account(
        room, "mm:test", cash=1_000_000.0, positions={"AAA": 10_000.0, "BBB": 1_000.0},
        owner_type="market_maker",
    )
    _store, _news, engine = make_engine(runner=make_runner([])[2])
    run_tick(engine, room, t(10))
    variant_id = variant_for_card(room, card_map["notice"])
    assert public_observation(room, variant_id) is None

    mm = MarketMaker(cfg=MarketMakerConfig(account_id="mm:test", spread_pct=0.02, min_qty=1.0))
    with in_room(room):
        mm.tick_once(now=t(15), record_trace=True)
    trace = latest_trace(
        room, account_id="mm:test", role=trace_service.ROLE_MARKET_MAKER
    )
    assert trace is not None
    assert trace["judgment"]["guidance_applied"] == []
    assert any(
        skipped.get("reason") == "NOT_OBSERVED_BY_ROLE"
        for skipped in trace["extra"]["guidance"]["skipped"]
    )
    quotes = {q["symbol"]: q for q in trace["judgment"]["quotes"]}
    assert quotes["AAA"]["effective_spread"] == pytest.approx(
        quotes["AAA"]["base_spread"], rel=1e-9
    )
    # Once a real delivery reaches the MM account, the same issuance applies.
    make_account(room, "mm:test", cash=1_000_000.0, owner_type="market_maker", news_user=True)
    with in_room(room):
        from ifrontier.infra.sqlite.event_store import SqliteEventStore

        news = NewsService(SqliteEventStore())

        # deliver the exact variant to the MM account directly (real receipt)
        _did, delivery_event = news.deliver_variant(
            variant_id=variant_id,
            to_player_id="mm:test",
            from_actor_id="system",
            visibility_level="NORMAL",
            delivery_reason="INTELLIGENCE:mm-observed",
            now=t(20),
        )
    assert delivery_event is not None
    with in_room(room):
        mm.tick_once(now=t(21), record_trace=True)
    trace2 = latest_trace(
        room, account_id="mm:test", role=trace_service.ROLE_MARKET_MAKER
    )
    assert trace2 is not None and trace2["trace_id"] != trace["trace_id"]
    assert trace2["judgment"]["guidance_applied"]
    assert trace2["judgment"]["guidance_applied"][0]["observation_kind"] == "delivery"
    quotes2 = {q["symbol"]: q for q in trace2["judgment"]["quotes"]}
    assert quotes2["AAA"]["effective_spread"] > quotes2["AAA"]["base_spread"] * 1.5


# ---------------------------------------------------------------------------
# End-to-end: same visible claim, different cheap judgment (follow / contrarian)
# ---------------------------------------------------------------------------


def test_same_visible_claim_follow_vs_contrarian_traders_fill_in_real_book(
    world_env: WorldEnv,
) -> None:
    good_text = "AAA 盈利增长，订单突破，公司上调全年预期。"
    guidance = {
        "id": "fade-crowd",
        "targets": [
            {
                "role": "retail",
                "cohort_id": "ret_contra",
                "decision": "contrarian",
                "symbols": ["AAA"],
                "size_multiplier": 1.0,
                "ttl_seconds": 600,
                "note": "逆势交易者：见到利好反而卖出",
            }
        ],
    }
    plan = {
        "plan_id": "plan:follow-vs-fade",
        "story_key": "follow-vs-fade",
        "steps": [
            {
                "step_id": "tip-three-bots",
                "version": "success",
                "channel": "private",
                "targets": {
                    "candidates": [
                        {
                            "source": "users",
                            "ids": ["bot:ret:8", "bot:ret:9", "bot:ret:10"],
                        }
                    ],
                    "quota": 3,
                },
                "delivery_reason": "INTELLIGENCE:tip",
                "delay_seconds": 0,
                "effective_delay_seconds": 0,
            }
        ],
    }
    pkg = package(
        [
            card(
                "good",
                text=good_text,
                symbols=["AAA"],
                guidance=guidance,
                delivery_plan=plan,
                schedule_offset=10,
                # Hidden truth contradicts the visible text.  If any bot used
                # it, the follow bot would not buy; nothing may leak it.
                truth_payload={"direction": "DOWN", "secret": "TRUTH-SECRET-42"},
            )
        ]
    )
    room, card_map = prepare_room(world_env, pkg, label="contrarian")
    setup_market(room)
    for idx in (8, 9, 10):
        make_account(
            room,
            f"bot:ret:{idx}",
            cash=100_000.0,
            positions={"AAA": 50.0, "BBB": 50.0},
            owner_type="bot",
            news_user=True,
        )
    make_account(room, "user:buyer", cash=200_000.0)
    make_account(room, "user:seller", cash=10_000.0, positions={"AAA": 500.0})
    with in_room(room):
        # Do not cross each other (bid 9.98 < ask 10.02), but both sit inside
        # the ordinary bot limit offsets around ~10.0.
        submit_limit_order(
            account_id="user:buyer", symbol="AAA", side="BUY", price=9.98, quantity=300.0
        )
        submit_limit_order(
            account_id="user:seller", symbol="AAA", side="SELL", price=10.02, quantity=300.0
        )

    cohorts = [
        # Guided contrarian: its own trait is follow, the trusted card preselects
        # the opposite reaction for this exact variant.
        cohort("ret_contra", "bot:ret:8", judgment_mode="follow"),
        # Ordinary news-following retail trader.
        cohort("ret_follow", "bot:ret:9", judgment_mode="follow"),
        # A trader that judges differently by its own cheap trait, no guidance.
        cohort("ret_trait", "bot:ret:10", judgment_mode="contrarian"),
    ]
    _store, _news, runner = make_runner(cohorts)
    _estore, _enews, engine = make_engine(runner=runner)
    run_tick(engine, room, t(10))
    variant_id = variant_for_card(room, card_map["good"])

    trace_follow = latest_trace(room, account_id="bot:ret:9", variant_id=variant_id)
    trace_contra = latest_trace(room, account_id="bot:ret:8", variant_id=variant_id)
    trace_trait = latest_trace(room, account_id="bot:ret:10", variant_id=variant_id)
    assert trace_follow is not None and trace_contra is not None and trace_trait is not None

    # All three read the exact same visible material (text), never hidden truth.
    for trace in (trace_follow, trace_contra, trace_trait):
        visible = next(m for m in trace["materials"] if m.get("type") == "visible_news")
        assert visible["text"] == good_text
        blob = json.dumps(trace, ensure_ascii=False, default=str)
        assert "TRUTH-SECRET-42" not in blob
        assert "truth_payload" not in blob
        assert trace["noticed"] is True

    # 1) Ordinary news-sensitive trader: positive visible claim -> BUY, real fill.
    assert trace_follow["guidance_id"] == ""
    dec_follow = trace_follow["judgment"]["decisions"][0]
    assert dec_follow["action"] == "BUY"
    assert dec_follow["symbol"] == "AAA"
    assert dec_follow["judgment_mode"] == "follow"
    assert dec_follow["guidance_applied"] is False
    assert trace_follow["fills"] and any(
        f.get("buy_account_id") == "bot:ret:9" for f in trace_follow["fills"]
    )
    assert trace_follow["outcome"] == "FILLED"

    # 2) Guided contrarian: same visible positive claim -> SELL (opposite), real fill.
    assert trace_contra["guidance_id"] == "fade-crowd"
    dec_contra = trace_contra["judgment"]["decisions"][0]
    assert dec_contra["action"] == "SELL"
    assert dec_contra["judgment_mode"] == "contrarian"
    assert dec_contra["guidance_applied"] is True
    assert any(m.get("type") == "system_guidance" for m in trace_contra["materials"])
    assert trace_contra["fills"] and any(
        f.get("sell_account_id") == "bot:ret:8" for f in trace_contra["fills"]
    )

    # 3) Own-trait contrarian (no guidance): same visible material -> SELL, real fill.
    assert trace_trait["guidance_id"] == ""
    dec_trait = trace_trait["judgment"]["decisions"][0]
    assert dec_trait["action"] == "SELL"
    assert dec_trait["judgment_mode"] == "contrarian"
    assert dec_trait["guidance_applied"] is False
    assert not any(m.get("type") == "system_guidance" for m in trace_trait["materials"])
    assert trace_trait["fills"] and any(
        f.get("sell_account_id") == "bot:ret:10" for f in trace_trait["fills"]
    )

    # Real trades in the matching engine carry the opposite sides and accounts.
    trades = trades_for(room, "AAA")
    assert any(
        t["event_id"] in {f["event_id"] for f in trace_follow["fills"]} for t in trades
    )
    assert any(
        t["event_id"] in {f["event_id"] for f in trace_contra["fills"]} for t in trades
    )
    assert any(
        t["event_id"] in {f["event_id"] for f in trace_trait["fills"]} for t in trades
    )
    assert count(
        room,
        "SELECT COUNT(*) FROM orders WHERE account_id IN ('bot:ret:8','bot:ret:9','bot:ret:10') "
        "AND symbol = 'BBB'",
    ) == 0


# ---------------------------------------------------------------------------
# Market session: closed market records the decision, defers guidance, no order
# ---------------------------------------------------------------------------


def test_closed_market_defers_guidance_then_applies_it_at_open(
    world_env: WorldEnv, monkeypatch
) -> None:
    guidance = {
        "id": "wrong-symbol-session",
        "targets": [
            {
                "role": "retail",
                "decision": "wrong_symbol",
                "target_symbol": "BBB",
                "size_multiplier": 1.5,
                "ttl_seconds": 3600,
                "note": "休市只记录决策；开市后才按预设反应误买 BBB",
            }
        ],
    }
    plan = {
        "plan_id": "plan:session-guidance",
        "story_key": "session-guidance",
        "steps": [
            {
                "step_id": "public-announce",
                "version": "success",
                "channel": "broadcast",
                "delay_seconds": 0,
                "effective_delay_seconds": 0,
            }
        ],
    }
    pkg = package(
        [
            card(
                "notice",
                text=BAD_NEWS_TEXT,
                symbols=["AAA"],
                guidance=guidance,
                delivery_plan=plan,
                schedule_offset=10,
            )
        ]
    )
    # 600-second game days; day 1 is a holiday, day 2 trades.
    room, card_map = prepare_room(
        world_env,
        pkg,
        label="session",
        extra_settings={
            "seconds_per_game_day": 600,
            "holiday_every_days": 1,
            "holiday_length_days": 1,
        },
    )
    setup_market(room)
    make_account(
        room,
        "bot:ret:5",
        cash=100_000.0,
        positions={"AAA": 50.0, "BBB": 50.0},
        owner_type="bot",
        news_user=True,
    )
    make_account(room, "user:buyer", cash=200_000.0)
    with in_room(room):
        submit_limit_order(
            account_id="user:buyer", symbol="AAA", side="BUY", price=10.0, quantity=300.0
        )
        submit_limit_order(
            account_id="user:buyer", symbol="BBB", side="BUY", price=20.0, quantity=300.0
        )

    runner = make_runner([cohort("ret_a", "bot:ret:5")])[2]
    _store, _news, engine = make_engine(runner=runner)

    holiday_now = EPOCH + timedelta(seconds=610)  # day 1, holiday
    monkeypatch.setenv("IF_GAME_NOW_UTC", iso(holiday_now))
    run_tick(engine, room, holiday_now)
    variant_id = variant_for_card(room, card_map["notice"])
    issuance = list_issuances(room, variant_id=variant_id)[0]

    # Closed market: decision is observable, no order/trade, guidance not spent.
    assert orders_for(room, "bot:ret:5") == []
    assert trades_for(room, "AAA") == [] and trades_for(room, "BBB") == []
    assert guidance_remaining(room, issuance, "bot:ret:5") == 1
    trace_closed = latest_trace(room, account_id="bot:ret:5", variant_id=variant_id)
    assert trace_closed is not None
    assert trace_closed["trigger_type"] == "broadcast"
    assert trace_closed["fills"] == [] and trace_closed["orders"] == []
    assert trace_closed["judgment"]["decisions"][0]["symbol"] == "AAA"
    assert trace_closed["judgment"]["decisions"][0]["guidance_applied"] is False
    assert any(f.get("code") == "MARKET_CLOSED" for f in trace_closed["failures"])
    assert any(
        skipped.get("reason") == "MARKET_NOT_TRADING_DEFERRED"
        for skipped in trace_closed["extra"]["guidance"]["skipped"]
    )

    # Day 2 opens: the pending market-open reaction applies the still-valid
    # guidance and really fills the wrong-symbol sell against the resting bid.
    open_now = EPOCH + timedelta(seconds=1210)  # day 2, trading
    monkeypatch.setenv("IF_GAME_NOW_UTC", iso(open_now))
    with in_room(room):
        opened = runner.maybe_react_on_market_open()
    assert opened
    trace_open = latest_trace(room, account_id="bot:ret:5", variant_id=variant_id)
    assert trace_open is not None and trace_open["trace_id"] != trace_closed["trace_id"]
    assert trace_open["trigger_type"] == "market_open"
    decision_open = trace_open["judgment"]["decisions"][0]
    assert decision_open["symbol"] == "BBB"
    assert decision_open["signal_symbol"] == "AAA"
    assert decision_open["guidance_applied"] is True
    assert trace_open["fills"] and any(
        f.get("sell_account_id") == "bot:ret:5" and f.get("symbol") == "BBB"
        for f in trace_open["fills"]
    )
    assert any(
        t["event_id"] == trace_open["fills"][0]["event_id"]
        for t in trades_for(room, "BBB")
    )
    assert guidance_remaining(room, issuance, "bot:ret:5") == 0
    assert orders_for(room, "bot:ret:5") and all(
        o["symbol"] == "BBB" for o in orders_for(room, "bot:ret:5") if o["status"] != "CANCELLED"
    )
