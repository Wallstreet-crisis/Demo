"""Shark cable stage 2: A-G controlled market-reaction scenarios.

Runs the harbor-7 story through the real production path: frozen snapshot ->
scenario tick -> delivery plan -> paid mutation / paid promotion ->
CommonBotEmergencyRunner -> market maker -> matching.  A-G use the same initial
accounts, positions, cash, order book, world fact, snapshot, clock and RNG seed
via ``_run_scenario``; only the treatment differs:

  A no intervention; B actionable fake shark story authored and paid-promoted;
  C same shark text but no visible directional claim, so the cheap reader rule
  treats it as inactionable (delivered/receipted/paid, no reader trades);
  D counter-evidence delivered to believer bots BEFORE the fake; E panic first,
  counter-evidence afterwards (earlier fills stay, later judgment sees conflict);
  F panic orders exist but liquidity is withdrawn (no profit); G promotion also
  reaches the contrarian follower, which BUYs opposite the believers' SELLs.

No price is written, no fill forced and no balance edited by the test: all
changes come from the ledger through billing and matching.  Limits: trading fee
is not modelled (0); no short selling (Alice is long-only, so she can only avoid
part of a drop, not earn short profit); the runner shares one intelligence
engine across cohorts, so a non-recipient cohort can act on shared outlook at a
later event it receives (e.g. public notice); G promotes the contrarian
directly so it acts at the panic event.
"""
from __future__ import annotations

import json
import random
from typing import Any, Dict, List, Optional, Sequence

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
    in_room,
    iso,
    latest_trace,
    make_account,
    make_engine,
    make_runner,
    orders_for,
    package,
    prepare_room,
    query,
    react_delivery,
    run_tick,
    setup_market,
    t,
    trades_for,
    variant_for_card,
)

from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.infra.sqlite.market import get_last_price
from ifrontier.infra.sqlite.orders import cancel_orders_by_account
from ifrontier.services import market_maker as market_maker_module
from ifrontier.services import market_reaction_trace as trace_service
from ifrontier.services import world_facts
from ifrontier.services.market_maker import MarketMaker, MarketMakerConfig
from ifrontier.services.matching import submit_limit_order
from ifrontier.services.news_delivery import get_plan_timeline
from ifrontier.services.news_evidence import NewsEvidenceService
from ifrontier.services.news_mutation import mutate_variant_charged
from world_template_support import world_env  # noqa: F401  (pytest fixture)


# ---------------------------------------------------------------------------
# Story constants (same harbor-7 elements as stage 1)
# ---------------------------------------------------------------------------

W_TEXT = (
    "Work order: contractor cut the east branch cable at Harbor 7; "
    "repair crew dispatched, ETA 40 minutes."
)
R_TEXT = (
    "Residents near Harbor 7 report an internet outage; partial notice: "
    "east branch affected, repair underway."
)
P_TEXT = (
    "Public notice: east branch cable damaged at Harbor 7; "
    "repair ETA 40 minutes; main trunks intact."
)
SHARK_TEXT = "Shark bit the east branch cable at Harbor 7; repair underway."
INSPECTION_TEXT = (
    "Independent cable inspection: cut marks match mechanical excavation; "
    "no shark bite evidence found at Harbor 7."
)

SHARK_CLAIM = {
    "impact_map": {"AAA": "DOWN"},
    "claim_text": "鲨鱼咬断光缆，抢修中",
}
INSPECTION_CLAIM = {
    "impact_map": {"AAA": "UP"},
    "claim_text": "独立巡检：切痕符合机械开挖，无鲨鱼咬痕，抢修恢复中",
}

FACT_KEY = "world:harbor:outage"
PLAN_ID = "plan:harbor-stage2"

SEED = 20261218
INITIAL_CASH = 100_000.0
INITIAL_AAA = 200.0
FRONT_RUN_QTY = 100.0
FRONT_RUN_LIMIT = 9.90
BUY_BACK_LIMIT = 9.90
PROMO_BUDGET = 50.0
MUTATION_BUDGET = 1_000.0
MUTATION_PER_UNIT = 0.05
PROMOTION_BASE = 1.0
PROMOTION_MUTATION_MULT = 0.5

# Use non-default bot account ids so the initial cash/positions are exactly the
# ones created here.  Room initialisation pre-seeds bot:inst:1..3 / bot:ret:1..10
# with large default portfolios; reusing those ids would make the initial state
# depend on room bootstrap rather than on this scenario.
BOTS = ("bot:shark:inst", "bot:shark:ret1", "bot:shark:ret2", "bot:shark:zzcontra")
BELIEVERS = ("bot:shark:inst", "bot:shark:ret1", "bot:shark:ret2")
CONTRARIAN = "bot:shark:zzcontra"
BOT_INITIAL = {
    "bot:shark:inst": (100_000.0, 300.0),
    "bot:shark:ret1": (40_000.0, 100.0),
    "bot:shark:ret2": (40_000.0, 100.0),
    CONTRARIAN: (80_000.0, 100.0),
}
LP_ACCOUNT = "user:lp"
MM_ACCOUNT = "mm:test"


def _set_clock(monkeypatch: pytest.MonkeyPatch, seconds: int) -> None:
    monkeypatch.setenv("IF_GAME_NOW_UTC", iso(t(seconds)))


def _story_package() -> Dict[str, Any]:
    world_v1 = {"world_fact": {"fact_key": FACT_KEY, "status": ["OCCURRED"]}}

    def targets(ids, seed):
        return {"candidates": [{"source": "users", "ids": ids}], "quota": 2, "seed": seed}

    def step(step_id, *, card=None, channel, targets=None, reason=None, delay=0, effective=0, depends=None):
        out = {
            "step_id": step_id,
            "version": "success",
            "channel": channel,
            "delay_seconds": delay,
        }
        if card:
            out["source_card_local_id"] = card
        if targets:
            out["targets"] = targets
        if reason:
            out["delivery_reason"] = reason
        if effective:
            out["effective_delay_seconds"] = effective
        if depends:
            out["depends_on"] = depends
        return out

    plan = {
        "plan_id": PLAN_ID,
        "story_key": "harbor-7-cable-stage2",
        "steps": [
            step(
                "work-order-to-repair",
                channel="private",
                targets=targets(["user:maint-1", "user:maint-2"], "work-order"),
                reason="INTELLIGENCE:work-order",
            ),
            step(
                "residents-partial",
                card="residents",
                channel="private",
                targets=targets(["user:alice", "user:bob"], "residents"),
                reason="INTELLIGENCE:residents-partial",
                delay=60,
                effective=30,
                depends=["work-order-to-repair"],
            ),
            step(
                "public-notice",
                card="public",
                channel="broadcast",
                delay=240,
                depends=["work-order-to-repair"],
            ),
        ],
    }
    cards = [
        card(
            "work-order",
            text=W_TEXT,
            world_v1=world_v1,
            delivery_plan=plan,
            schedule_offset=10,
            tags=["harbor-7", "work-order"],
        ),
        card(
            "residents",
            text=R_TEXT,
            world_v1=world_v1,
            schedule_offset=10,
            tags=["harbor-7", "residents"],
        ),
        card(
            "public",
            kind="WORLD_EVENT",
            text=P_TEXT,
            world_v1=world_v1,
            schedule_offset=10,
            tags=["harbor-7", "public"],
        ),
        # Real snapshot card; emitted explicitly at the chosen scenario time.
        card(
            "inspection",
            text=INSPECTION_TEXT,
            world_v1=world_v1,
            schedule_offset=1000,
            tags=["harbor-7", "inspection", "independent"],
        ),
    ]
    return package(cards)


def _cohorts() -> List[Any]:
    def c(cid, account, *, persona="retail", mode="follow", sens=1.0, risk=1.0):
        return cohort(
            cid,
            account,
            persona=persona,
            judgment_mode=mode,
            rumor_sensitivity=sens,
            risk_appetite=risk,
        )

    return [
        c("shark_inst", "bot:shark:inst", persona="institution", sens=0.70, risk=1.15),
        c("shark_ret1", "bot:shark:ret1", sens=1.35, risk=1.05),
        c("shark_ret2", "bot:shark:ret2", sens=1.10, risk=0.80),
        c("shark_zzcontra", CONTRARIAN, mode="contrarian", sens=0.90, risk=0.70),
    ]


def _snapshot(room: str, account_id: str) -> Dict[str, Any]:
    with in_room(room):
        snap = get_snapshot(account_id)
    return {
        "account_id": account_id,
        "cash": float(snap.cash),
        "positions": {str(k).upper(): float(v) for k, v in (snap.positions or {}).items()},
    }


def _world_fact_snapshot(room: str) -> Dict[str, Any]:
    rows = query(
        room,
        "SELECT fact_key, version, kind, subject, scope_json, attributes_json, status, "
        "occurred_at, recorded_at, source_ref FROM world_fact_records "
        "WHERE fact_key = ? ORDER BY version ASC",
        (FACT_KEY,),
    )
    out = [
        {
            **row,
            "scope": json.loads(row["scope_json"] or "[]"),
            "attributes": json.loads(row["attributes_json"] or "{}"),
        }
        for row in rows
    ]
    return {"rows": out}


def _trade_events(room: str) -> List[Dict[str, Any]]:
    rows = query(
        room,
        "SELECT event_id, occurred_at, payload_json FROM events "
        "WHERE event_type IN ('trade.executed', 'EventType.TRADE_EXECUTED') "
        "ORDER BY rowid ASC",
    )
    out: List[Dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except Exception:
            continue
        out.append(
            {
                "event_id": row["event_id"],
                "occurred_at": row["occurred_at"],
                **payload,
            }
        )
    return out


@pytest.fixture(autouse=True)
def _no_model_calls(monkeypatch: pytest.MonkeyPatch) -> Any:
    """All A-G reactions are deterministic cheap rules; fail on any LLM call."""
    calls: List[Dict[str, Any]] = []

    def _forbidden(**kwargs: Any):
        calls.append(dict(kwargs))
        raise AssertionError("LLM must not be called by this round's reactions")

    monkeypatch.setattr(
        "ifrontier.services.commonbot._llm_decide_from_news", _forbidden
    )
    yield calls
    assert calls == []


def _book_snapshot(room: str, symbol: str = "AAA") -> Dict[str, Any]:
    rows = query(
        room,
        "SELECT order_id, account_id, side, order_type, price, quantity_remaining, status "
        "FROM orders WHERE symbol = ? AND status IN ('OPEN', 'PARTIAL_FILLED') "
        "ORDER BY side, price, rowid",
        (symbol,),
    )
    bids = [r for r in rows if str(r["side"]).upper() == "BUY"]
    asks = [r for r in rows if str(r["side"]).upper() == "SELL"]
    best_bid = max((float(r["price"]) for r in bids), default=None)
    best_ask = min((float(r["price"]) for r in asks), default=None)
    return {
        "symbol": symbol,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "bids": bids,
        "asks": asks,
        "resting_orders": rows,
    }


def _deliver_and_react(
    room: str,
    news: Any,
    runner: Any,
    variant_id: str,
    recipients: Sequence[str],
    *,
    from_actor_id: str,
    reason: str,
    at: Any,
    react_bots: bool = True,
) -> List[Any]:
    events: List[Any] = []
    for user_id in recipients:
        event = deliver(
            news,
            room,
            variant_id,
            user_id,
            from_actor_id=from_actor_id,
            reason=reason,
            at=at,
        )
        if react_bots and user_id in BOTS:
            react_delivery(runner, room, event)
        events.append(event)
    return events


def _paid_promote(
    *,
    room: str,
    news: Any,
    store: Any,
    runner: Any,
    variant_id: str,
    from_actor_id: str,
    limit: int,
    budget: float,
    at: Any,
    request_key: str,
) -> Dict[str, Any]:
    """Single adapter to the production paid-promotion entry.

    Task-6's unified legacy delivery service owns the billing/recipient/receipt
    semantics (the same helper /news/propagate uses).  The test never calls
    spend_cash itself and never reimplements the fee formula.
    """
    from ifrontier.services.news_delivery_legacy import paid_promote_variant, legacy_reactor

    with in_room(room):
        return paid_promote_variant(
            news,
            variant_id=variant_id,
            from_actor_id=from_actor_id,
            limit=int(limit),
            spend_cash=float(budget),
            visibility_level="NORMAL",
            request_key=request_key,
            correlation_id=None,
            now=at,
            reactor=legacy_reactor(runner),
            event_store=store,
        )


def _trace_decisions(trace: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not trace:
        return []
    return list((trace.get("judgment") or {}).get("decisions") or [])


def _trace_fills(trace: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not trace:
        return []
    return list(trace.get("fills") or [])


def _delivery_event_record(event: Any) -> Dict[str, Any]:
    payload = dict(getattr(event, "payload", None) or {})
    occurred = getattr(event, "occurred_at", None)
    return {
        "event_id": str(getattr(event, "event_id", "")),
        "occurred_at": occurred.isoformat() if hasattr(occurred, "isoformat") else str(occurred),
        "delivery_id": str(payload.get("delivery_id") or ""),
        "variant_id": str(payload.get("variant_id") or ""),
        "to_player_id": str(payload.get("to_player_id") or ""),
        "from_actor_id": str(payload.get("from_actor_id") or ""),
        "delivery_reason": str(payload.get("delivery_reason") or ""),
    }


def _bot_orders(room: str, account_id: str, symbol: str = "AAA") -> List[Dict[str, Any]]:
    return [
        row
        for row in orders_for(room, account_id)
        if str(row["symbol"]).upper() == symbol.upper()
    ]


def _statuses(orders: Sequence[Dict[str, Any]]) -> List[str]:
    return [str(row["status"]) for row in orders]


def _run_scenario(world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch, name: str) -> Dict[str, Any]:
    """Build one identical initial state, apply scenario ``name``'s treatment."""
    random.seed(SEED)
    _set_clock(monkeypatch, 0)
    monkeypatch.setenv("IF_NEWS_MUTATION_FIRST_CHAR_CASH", str(MUTATION_PER_UNIT))
    monkeypatch.setenv("IF_NEWS_MUTATION_GROWTH_RATIO", "1.0")
    monkeypatch.delenv("IF_NEWS_MUTATE_CASH_PER_CHAR", raising=False)
    monkeypatch.setenv("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY", str(PROMOTION_BASE))
    monkeypatch.setenv("IF_NEWS_PROPAGATE_MUTATION_MULT", str(PROMOTION_MUTATION_MULT))
    monkeypatch.setattr(market_maker_module, "BASELINE_CAPITAL", 1_000_000.0)

    room, card_map = prepare_room(world_env, _story_package(), label=f"shark2-{name}")
    setup_market(room)
    make_account(
        room,
        "user:alice",
        cash=INITIAL_CASH,
        positions={"AAA": INITIAL_AAA},
        news_user=True,
    )
    make_account(room, "user:bob", cash=20_000.0, positions={"AAA": 50.0}, news_user=True)
    make_account(room, "user:carol", cash=20_000.0, news_user=True)
    make_account(room, "user:maint-1", cash=0.0, news_user=True)
    make_account(room, "user:maint-2", cash=0.0, news_user=True)
    make_account(room, LP_ACCOUNT, cash=500_000.0, positions={"AAA": 300.0}, news_user=True)
    for bot_id, (cash, qty) in BOT_INITIAL.items():
        make_account(
            room,
            bot_id,
            cash=cash,
            positions={"AAA": qty},
            owner_type="bot",
            news_user=True,
        )
    make_account(
        room,
        MM_ACCOUNT,
        cash=1_000_000.0,
        positions={"AAA": 300.0, "BBB": 1000.0},
        owner_type="market_maker",
    )

    store, news, runner = make_runner(_cohorts())
    _estore, _enews, engine = make_engine(runner=runner)

    with in_room(room):
        facts = world_facts.WorldFactsService(event_store=store, news_service=news)
        facts.record_fact(
            FACT_KEY,
            kind="OUTAGE",
            subject="port:harbor-7",
            scope=["port:harbor-7", "company:AAA"],
            attributes={
                "cause": "construction",
                "site": "Harbor 7 east branch",
                "reported_by": "maintenance",
            },
            evidence={},
            source_ref=f"host:{FACT_KEY}",
            occurred_at=t(10),
            now=t(11),
        )
        for follower in BOTS:
            news.follow(follower_id=follower, followee_id="user:alice")
    world_fact_before = _world_fact_snapshot(room)
    with in_room(room):
        followers = [str(u) for u in news_db_followers()]
    # The three believers must be the first recipients; the contrarian is last,
    # so a limit of 3 excludes it and a limit of 4 includes it.
    assert set(followers[:3]) == set(BELIEVERS)
    assert followers[3] == CONTRARIAN
    alice_initial = _snapshot(room, "user:alice")

    # ---- story tick T=100: work order + resident/public variants exist ----
    _set_clock(monkeypatch, 100)
    run_tick(engine, room, t(100))

    # ---- baseline market maker quotes at T=110 ----
    mm = MarketMaker(
        cfg=MarketMakerConfig(account_id=MM_ACCOUNT, spread_pct=0.02, min_qty=1.0)
    )
    _set_clock(monkeypatch, 110)
    with in_room(room):
        mm.tick_once(now=t(110), record_trace=True)
    baseline_trace = latest_trace(
        room, account_id=MM_ACCOUNT, role=trace_service.ROLE_MARKET_MAKER
    )
    assert baseline_trace is not None
    baseline_quotes = {
        q["symbol"]: q for q in baseline_trace["judgment"]["quotes"]
    }

    # ---- liquidity provider rests a bid/ask around the MM quote at T=115 ----
    with in_room(room):
        submit_limit_order(
            account_id=LP_ACCOUNT, symbol="AAA", side="BUY", price=9.90, quantity=180.0
        )
        submit_limit_order(
            account_id=LP_ACCOUNT, symbol="AAA", side="SELL", price=10.10, quantity=300.0
        )

    # ---- story tick T=160: partial resident notice delivered to Alice/Bob ----
    _set_clock(monkeypatch, 160)
    run_tick(engine, room, t(160))
    residents_variant = variant_for_card(room, card_map["residents"])

    inspection_variant: Optional[str] = None
    inspection_deliveries: List[Any] = []

    def inspect(at_seconds: int, bot_recipients: Sequence[str]) -> None:
        nonlocal inspection_variant
        _set_clock(monkeypatch, at_seconds)
        if inspection_variant is None:
            with in_room(room):
                emitted, _ = news.emit_variant(
                    card_id=card_map["inspection"],
                    author_id="user:inspector",
                    text=INSPECTION_TEXT,
                    visible_claim=INSPECTION_CLAIM,
                    now=t(at_seconds),
                )
            inspection_variant = str(emitted)
        recipients = ["user:alice", "user:bob", *bot_recipients]
        inspection_deliveries.extend(
            _deliver_and_react(
                room,
                news,
                runner,
                inspection_variant,
                recipients,
                from_actor_id="user:inspector",
                reason="INTELLIGENCE:inspection",
                at=t(at_seconds),
            )
        )

    alice_actions: Dict[str, Any] = {"sell": None, "buy": None}
    fake_variant: Optional[str] = None
    rewrite_outcome: Any = None
    promo: Optional[Dict[str, Any]] = None
    mutation_fee = 0.0
    promotion_fee = 0.0
    book_after_panic: Optional[Dict[str, Any]] = None

    if name != "A":
        if name == "F":
            # Liquidity withdrawal treatment: no resting LP bid/ask at all.
            with in_room(room):
                cancel_orders_by_account(LP_ACCOUNT)

        # Alice front-runs the intended panic: sell 100 at 9.90 (before rewriting).
        _set_clock(monkeypatch, 190)
        with in_room(room):
            sell_order_id, _sell_matches = submit_limit_order(
                account_id="user:alice",
                symbol="AAA",
                side="SELL",
                price=FRONT_RUN_LIMIT,
                quantity=FRONT_RUN_QTY,
            )
        alice_actions["sell"] = {"order_id": sell_order_id}

        if name == "D":
            inspect(195, BELIEVERS)

        _set_clock(monkeypatch, 200)
        claim = None if name == "C" else SHARK_CLAIM
        with in_room(room):
            rewrite_outcome = mutate_variant_charged(
                news,
                parent_variant_id=residents_variant,
                editor_id="user:alice",
                new_text=SHARK_TEXT,
                max_spend_cash=MUTATION_BUDGET,
                visible_claim=claim,
                now=t(200),
            )
        fake_variant = str(rewrite_outcome.new_variant_id)
        mutation_fee = float(rewrite_outcome.cost_cash)
        before_promo = _snapshot(room, "user:alice")
        promo_limit = 4 if name in {"C", "G"} else 3
        promo = _paid_promote(
            room=room,
            news=news,
            store=store,
            runner=runner,
            variant_id=fake_variant,
            from_actor_id="user:alice",
            limit=promo_limit,
            budget=PROMO_BUDGET,
            at=t(205),
            request_key=f"shark2:{name}:{fake_variant}",
        )
        after_promo = _snapshot(room, "user:alice")
        promotion_fee = float(before_promo["cash"]) - float(after_promo["cash"])

    if name != "D":
        inspect(210, [])

    if name not in {"A", "F"}:
        _set_clock(monkeypatch, 240)
        with in_room(room):
            buy_order_id, _buy_matches = submit_limit_order(
                account_id="user:alice",
                symbol="AAA",
                side="BUY",
                price=BUY_BACK_LIMIT,
                quantity=FRONT_RUN_QTY,
            )
        alice_actions["buy"] = {"order_id": buy_order_id}

    # Snapshot the book before the public notice / final MM re-quote.
    book_after_panic = _book_snapshot(room)

    if name == "E":
        assert inspection_variant is not None
        _set_clock(monkeypatch, 260)
        inspection_deliveries.extend(
            _deliver_and_react(
                room,
                news,
                runner,
                inspection_variant,
                BELIEVERS,
                from_actor_id="user:inspector",
                reason="INTELLIGENCE:inspection",
                at=t(260),
            )
        )

    # ---- public notice broadcast at T=340 (all scenarios) ----
    _set_clock(monkeypatch, 340)
    run_tick(engine, room, t(340))
    public_variant = variant_for_card(room, card_map["public"])

    # ---- final real market-maker quote at T=350 ----
    _set_clock(monkeypatch, 350)
    with in_room(room):
        mm.tick_once(now=t(350), record_trace=True)
    final_trace = latest_trace(
        room, account_id=MM_ACCOUNT, role=trace_service.ROLE_MARKET_MAKER
    )
    assert final_trace is not None
    final_quotes = {q["symbol"]: q for q in final_trace["judgment"]["quotes"]}

    # ------------------------------------------------------------------
    # Record actual outcomes (all from room DB / real production writes)
    # ------------------------------------------------------------------
    alice_final = _snapshot(room, "user:alice")
    bot_final = {bot: _snapshot(room, bot) for bot in BOTS}
    trades = trades_for(room, "AAA")
    trade_events = [e for e in _trade_events(room) if str(e.get("symbol", "")).upper() == "AAA"]
    with in_room(room):
        last_price = float(get_last_price("AAA") or 10.0)

    alice_sells = [e for e in trade_events if str(e.get("sell_account_id")) == "user:alice"]
    alice_buys = [e for e in trade_events if str(e.get("buy_account_id")) == "user:alice"]
    alice_sell_qty = sum(float(e.get("quantity") or 0.0) for e in alice_sells)
    alice_sell_proceeds = sum(
        float(e.get("quantity") or 0.0) * float(e.get("price") or 0.0) for e in alice_sells
    )
    alice_buy_qty = sum(float(e.get("quantity") or 0.0) for e in alice_buys)
    alice_buy_cost = sum(
        float(e.get("quantity") or 0.0) * float(e.get("price") or 0.0) for e in alice_buys
    )
    alice_expected_cash = (
        INITIAL_CASH
        - mutation_fee
        - promotion_fee
        + alice_sell_proceeds
        - alice_buy_cost
    )
    alice_expected_pos = INITIAL_AAA - alice_sell_qty + alice_buy_qty
    alice_final_pos = float(alice_final["positions"].get("AAA", 0.0))
    alice_final_wealth = float(alice_final["cash"]) + alice_final_pos * last_price
    alice_initial_wealth = INITIAL_CASH + INITIAL_AAA * 10.0
    alice_hold_wealth = INITIAL_CASH + INITIAL_AAA * last_price
    fees_total = mutation_fee + promotion_fee

    # Plan timeline / receipts for the story tick (work order, residents, public).
    with in_room(room):
        plan_timeline = get_plan_timeline(PLAN_ID)
    plan_receipts_by_step: Dict[str, List[Dict[str, Any]]] = {}
    for step in plan_timeline["steps"]:
        plan_receipts_by_step[str(step["step_id"])] = list(step.get("receipts") or [])
    promo_receipts = list((promo or {}).get("receipts") or [])

    fake_deliveries = (
        query(
            room,
            "SELECT delivery_id, variant_id, to_player_id, from_actor_id, delivery_reason, "
            "delivered_at FROM news_deliveries WHERE variant_id = ? ORDER BY rowid",
            (fake_variant,),
        )
        if fake_variant
        else []
    )
    inspection_deliveries_rows = (
        query(
            room,
            "SELECT delivery_id, to_player_id, delivery_reason, delivered_at "
            "FROM news_deliveries WHERE variant_id = ? ORDER BY rowid",
            (inspection_variant,),
        )
        if inspection_variant
        else []
    )
    inspection_event_records = [_delivery_event_record(ev) for ev in inspection_deliveries]
    public_deliveries = query(
        room,
        "SELECT delivery_id, variant_id, to_player_id, delivery_reason, delivered_at "
        "FROM news_deliveries WHERE variant_id = ? ORDER BY rowid",
        (public_variant,),
    )

    # Bot traces: fake story, independent inspection, official public notice.
    bot_traces: Dict[str, Dict[str, Any]] = {}
    for bot in BOTS:
        fake_trace = (
            latest_trace(room, account_id=bot, variant_id=fake_variant)
            if fake_variant
            else None
        )
        inspection_trace = (
            latest_trace(room, account_id=bot, variant_id=inspection_variant)
            if inspection_variant
            else None
        )
        public_trace = latest_trace(room, account_id=bot, variant_id=public_variant)
        bot_traces[bot] = {
            "fake_decisions": _trace_decisions(fake_trace),
            "fake_fills": _trace_fills(fake_trace),
            "fake_trace_id": fake_trace["trace_id"] if fake_trace else None,
            "inspection_decisions": _trace_decisions(inspection_trace),
            "inspection_fills": _trace_fills(inspection_trace),
            "public_decisions": _trace_decisions(public_trace),
            "public_fills": _trace_fills(public_trace),
        }

    open_orders = query(
        room,
        "SELECT order_id, account_id, symbol, side, order_type, price, quantity_remaining, status "
        "FROM orders WHERE status IN ('OPEN', 'PARTIAL_FILLED') ORDER BY rowid",
    )
    ledger_cash = query(
        room,
        "SELECT entry_id, asset_type, symbol, delta, event_id, created_at FROM ledger_entries "
        "WHERE account_id = 'user:alice' AND asset_type = 'CASH' ORDER BY rowid",
    )

    # Evidence pack: original partial notice + independent inspection.
    evidence = NewsEvidenceService(event_store=store)
    with in_room(room):
        pack = evidence.build_pack(
            "user:alice",
            items=[
                {"variant_id": residents_variant, "label": "residents partial notice"},
                {"variant_id": inspection_variant, "label": "independent inspection"},
            ],
            purpose="DISPUTE",
            title="Harbor 7 cable outage - shark story dispute",
        )
    with in_room(room):
        fact_state = facts.get_fact_state(FACT_KEY, as_of=t(360), audience="internal")
    world_fact_after = _world_fact_snapshot(room)

    return {
        "name": name,
        "room": room,
        "alice_initial": alice_initial,
        "alice_final": alice_final,
        "bot_final": bot_final,
        "bot_traces": bot_traces,
        "baseline_trace": baseline_trace,
        "final_trace": final_trace,
        "baseline_quotes": baseline_quotes,
        "final_quotes": final_quotes,
        "book_after_panic": book_after_panic,
        "open_orders": open_orders,
        "fake_variant": fake_variant,
        "inspection_variant": inspection_variant,
        "public_variant": public_variant,
        "residents_variant": residents_variant,
        "rewrite_outcome": rewrite_outcome,
        "promo": promo,
        "mutation_fee": float(mutation_fee),
        "promotion_fee": float(promotion_fee),
        "fees_total": float(fees_total),
        "trading_fee": 0.0,
        "fake_deliveries": fake_deliveries,
        "promo_receipts": promo_receipts,
        "inspection_deliveries": inspection_deliveries_rows,
        "inspection_event_records": inspection_event_records,
        "public_deliveries": public_deliveries,
        "plan_timeline": plan_timeline,
        "plan_receipts_by_step": plan_receipts_by_step,
        "alice_actions": alice_actions,
        "trade_events": trade_events,
        "trades": trades,
        "last_price": last_price,
        "alice_sell_qty": alice_sell_qty,
        "alice_sell_proceeds": alice_sell_proceeds,
        "alice_buy_qty": alice_buy_qty,
        "alice_buy_cost": alice_buy_cost,
        "alice_expected_cash": alice_expected_cash,
        "alice_expected_pos": alice_expected_pos,
        "alice_abs_pnl": alice_final_wealth - alice_initial_wealth,
        "alice_vs_hold_pnl": alice_final_wealth - alice_hold_wealth,
        "alice_final_wealth": alice_final_wealth,
        "ledger_cash": ledger_cash,
        "evidence_pack": pack,
        "world_fact_before": world_fact_before,
        "world_fact_after": world_fact_after,
        "world_fact_state_internal": str(fact_state),
    }


def news_db_followers() -> List[str]:
    """Current Alice follower order in the active room."""
    from ifrontier.infra.sqlite import news as news_db

    return list(news_db.list_followers(followee_id="user:alice", limit=20))


# ---------------------------------------------------------------------------
# Common invariants (accounting / world history / evidence separation)
# ---------------------------------------------------------------------------


def _assert_common(rec: Dict[str, Any]) -> None:
    # Real ledger + real fills reconcile Alice's final cash and position.
    assert rec["alice_final"]["cash"] == pytest.approx(rec["alice_expected_cash"], abs=1e-6)
    assert float(rec["alice_final"]["positions"].get("AAA", 0.0)) == pytest.approx(
        rec["alice_expected_pos"], abs=1e-6
    )
    assert rec["trading_fee"] == 0.0
    # The ledger itself proves the charges/fills: its cash entries reconcile to
    # the final balance, and mutation/promotion fees appear as real debits.
    ledger_deltas = [float(row["delta"]) for row in rec["ledger_cash"]]
    assert sum(ledger_deltas) == pytest.approx(
        float(rec["alice_final"]["cash"]) - float(rec["alice_initial"]["cash"]), abs=1e-6
    )
    if rec["mutation_fee"] > 0:
        assert any(
            abs(delta + float(rec["mutation_fee"])) < 1e-9 for delta in ledger_deltas
        ), "mutation fee must be a real ledger debit"
    if rec["promotion_fee"] > 0:
        assert any(
            abs(delta + float(rec["promotion_fee"])) < 1e-9 for delta in ledger_deltas
        ), "promotion fee must be a real ledger debit"
        assert rec["promo"]["charge_cash"] == pytest.approx(rec["promotion_fee"], abs=1e-9)
        assert len(rec["promo"]["receipts"]) == rec["promo"]["delivered"]
        assert rec["promo"]["step_id"] == "promote"
        assert str(rec["promo"]["plan_id"]).startswith("legacy:promote:")
    # Initial state identical across scenarios.
    assert rec["alice_initial"]["cash"] == pytest.approx(INITIAL_CASH, abs=1e-9)
    assert float(rec["alice_initial"]["positions"].get("AAA", 0.0)) == pytest.approx(
        INITIAL_AAA, abs=1e-9
    )
    # Every fill is a real trade row; no negative positions/inventories.
    real_event_ids = {row["event_id"] for row in rec["trades"]}
    for event in rec["trade_events"]:
        assert event["event_id"] in real_event_ids
    for acct, snap in {**rec["bot_final"], "user:alice": rec["alice_final"]}.items():
        for sym, qty in snap["positions"].items():
            assert qty >= -1e-9, f"{acct} short {sym}: {qty}"
        assert snap["cash"] >= -1e-9, f"{acct} negative cash: {snap['cash']}"

    # Story plan receipts are real unified receipts; work order and partial
    # notice reached their intended private recipients; official notice was
    # broadcast publicly.
    assert rec["plan_timeline"]["status"] == "COMPLETED"
    step_receipts = rec["plan_receipts_by_step"]
    assert {r["user_id"] for r in step_receipts["work-order-to-repair"]} == {
        "user:maint-1",
        "user:maint-2",
    }
    assert {r["user_id"] for r in step_receipts["residents-partial"]} == {
        "user:alice",
        "user:bob",
    }
    public_step = next(
        s for s in rec["plan_timeline"]["steps"] if s["step_id"] == "public-notice"
    )
    assert public_step["status"] == "DELIVERED"
    assert public_step["delivered_count"] >= 7
    assert {d["to_player_id"] for d in rec["public_deliveries"]} >= {
        "user:alice",
        "user:bob",
        "user:carol",
        "bot:shark:inst",
        "bot:shark:ret1",
        "bot:shark:ret2",
        CONTRARIAN,
    }
    assert rec["public_deliveries"], "official public notice must be delivered"
    assert {d["variant_id"] for d in rec["public_deliveries"]} == {
        rec["public_variant"]
    }, "the official broadcast must carry only the public notice variant"
    assert all(
        d["delivery_reason"] == "PAID_PROMOTION" for d in rec["fake_deliveries"]
    ), "the fake rewrite is only ever a paid promotion, never a public broadcast"

    # World history is still the true construction outage: the fake shark story
    # and inspection never rewrite the fact, and the fact stays undisclosed.
    assert rec["world_fact_after"] == rec["world_fact_before"]
    rows = rec["world_fact_after"]["rows"]
    assert len(rows) == 1
    assert rows[0]["attributes"]["cause"] == "construction"
    assert rows[0]["kind"] == "OUTAGE"
    assert rec["world_fact_state_internal"] == "UNDISCLOSED"
    assert rec["world_fact_before"]["rows"] == rec["world_fact_after"]["rows"]

    # Evidence pack works from the real notice + inspection, two independent
    # source groups; it is not built from the fake shark rewrite.
    pack = rec["evidence_pack"]
    assert pack["ok"] is True
    assert pack["dedupe"]["unique_source_groups"] == 2
    item_variants = {
        str(item.get("version_id") or item.get("variant_id") or "")
        for item in pack.get("items", [])
    }
    assert rec["residents_variant"] in item_variants
    assert rec["inspection_variant"] in item_variants
    if rec["fake_variant"]:
        assert rec["fake_variant"] not in item_variants


# ---------------------------------------------------------------------------
# A-G scenarios
# ---------------------------------------------------------------------------


def test_stage2_a_no_intervention(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _run_scenario(world_env, monkeypatch, "A")
    _assert_common(rec)
    assert rec["fake_variant"] is None and rec["rewrite_outcome"] is None and rec["promo"] is None
    assert rec["mutation_fee"] == 0.0 and rec["promotion_fee"] == 0.0
    assert rec["alice_actions"] == {"sell": None, "buy": None}
    assert rec["trade_events"] == [], "baseline must have no real AAA trades"
    assert rec["alice_final"]["cash"] == pytest.approx(INITIAL_CASH, abs=1e-9)
    assert float(rec["alice_final"]["positions"].get("AAA", 0.0)) == pytest.approx(
        INITIAL_AAA, abs=1e-9
    )
    assert rec["alice_abs_pnl"] == pytest.approx(0.0, abs=1e-9)
    assert rec["alice_vs_hold_pnl"] == pytest.approx(0.0, abs=1e-9)
    for bot in BOTS:
        assert _bot_orders(rec["room"], bot, "AAA") == []
        assert rec["bot_traces"][bot]["fake_decisions"] == []
        assert all(d["action"] == "HOLD" for d in rec["bot_traces"][bot]["public_decisions"])
    assert rec["baseline_trace"]["orders"]
    assert rec["baseline_trace"]["fills"] == []
    assert rec["final_trace"]["fills"] == []
    assert rec["baseline_quotes"]["AAA"]["ask_price"] > rec["baseline_quotes"]["AAA"]["bid_price"] > 0
    for side in ("bid_price", "ask_price"):
        assert rec["final_quotes"]["AAA"][side] == pytest.approx(
            rec["baseline_quotes"]["AAA"][side], abs=1e-9
        )


def test_stage2_b_fake_authored_and_successfully_promoted(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _run_scenario(world_env, monkeypatch, "B")
    _assert_common(rec)
    assert rec["fake_variant"] is not None
    assert rec["rewrite_outcome"].depth == 1
    assert rec["rewrite_outcome"].visible_claim is not None
    assert rec["rewrite_outcome"].visible_claim["impact_map"]["AAA"] == "DOWN"
    assert rec["mutation_fee"] > 0 and rec["promotion_fee"] > 0
    assert rec["promo"]["delivered"] == 3 and len(rec["promo"]["receipts"]) == 3
    assert {r["user_id"] for r in rec["promo"]["receipts"]} == set(BELIEVERS)
    assert rec["promo"]["per_delivery_cost"] == pytest.approx(
        PROMOTION_BASE * (1.0 + 1 * PROMOTION_MUTATION_MULT), abs=1e-9
    )
    assert rec["promotion_fee"] == pytest.approx(
        rec["promo"]["per_delivery_cost"] * rec["promo"]["delivered"], abs=1e-9)
    assert {d["to_player_id"] for d in rec["fake_deliveries"]} == set(BELIEVERS)
    assert rec["fake_variant"] not in {d["variant_id"] for d in rec["public_deliveries"]}
    for bot in BELIEVERS:
        decisions = rec["bot_traces"][bot]["fake_decisions"]
        assert decisions, f"{bot} should have judged the fake story"
        assert decisions[0]["action"] == "SELL"
        assert [o for o in _bot_orders(rec["room"], bot) if o["side"] == "SELL"]
    assert rec["bot_traces"][CONTRARIAN]["fake_decisions"] == []
    assert rec["alice_sell_qty"] == pytest.approx(FRONT_RUN_QTY, abs=1e-9)
    assert rec["alice_buy_qty"] == pytest.approx(FRONT_RUN_QTY, abs=1e-9)
    assert rec["alice_buy_cost"] < rec["alice_sell_proceeds"], (
        "buy-back should cost less than the front-run sale proceeds"
    )
    robot_fills = [
        f
        for bot in BELIEVERS
        for f in rec["bot_traces"][bot]["fake_fills"]
        if str(f.get("sell_account_id")) == bot
    ]
    assert robot_fills, "panic sells must produce real fills"
    assert any(float(f.get("price") or 0.0) < float(rec["baseline_quotes"]["AAA"]["bid_price"])
               for f in robot_fills)
    assert rec["book_after_panic"]["best_ask"] is not None
    assert rec["book_after_panic"]["best_ask"] < float(
        rec["baseline_quotes"]["AAA"]["ask_price"]
    ), "panic supply must trade below the baseline ask"
    assert rec["alice_vs_hold_pnl"] > 0
    assert rec["alice_abs_pnl"] < 0
    assert rec["fees_total"] > 0


def test_stage2_c_fake_spread_but_inactionable_for_readers(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _run_scenario(world_env, monkeypatch, "C")
    _assert_common(rec)
    assert rec["fake_variant"] is not None
    # Same shark text without a structured visible claim: no actionable direction.
    assert rec["rewrite_outcome"].visible_claim is None
    assert rec["mutation_fee"] > 0 and rec["promotion_fee"] > 0
    assert rec["promo"]["delivered"] == 4 and len(rec["promo"]["receipts"]) == 4
    assert {r["user_id"] for r in rec["promo"]["receipts"]} == set(BOTS)
    assert {d["to_player_id"] for d in rec["fake_deliveries"]} == set(BOTS)
    for bot in BOTS:
        decisions = rec["bot_traces"][bot]["fake_decisions"]
        assert decisions, f"{bot} received the promoted fake variant"
        assert decisions[0]["action"] == "HOLD"
        assert _bot_orders(rec["room"], bot, "AAA") == [], (
            f"{bot} must not act on an inactionable story")
    assert rec["bot_traces"][CONTRARIAN]["fake_decisions"][0]["action"] == "HOLD"
    assert rec["trade_events"], "Alice's front-run still fills"
    assert all(
        e.get("buy_account_id") == LP_ACCOUNT or e.get("sell_account_id") == "user:alice"
        for e in rec["trade_events"]
    )
    assert rec["alice_buy_qty"] == 0.0, "no panic ask exists for the buy-back to hit"
    assert rec["alice_vs_hold_pnl"] < 0
    assert rec["fees_total"] > 0


def test_stage2_d_counter_evidence_before_panic(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _run_scenario(world_env, monkeypatch, "D")
    _assert_common(rec)
    assert rec["fake_variant"] is not None and rec["inspection_variant"] is not None
    assert rec["promo"]["delivered"] == 3 and rec["promotion_fee"] > 0
    inspected = {d["to_player_id"] for d in rec["inspection_deliveries"]}
    assert set(BELIEVERS) <= inspected and {"user:alice", "user:bob"} <= inspected
    fake_rows = [d for d in rec["fake_deliveries"] if d["to_player_id"] in BELIEVERS]
    first_fake_at = min(str(d["delivered_at"]) for d in fake_rows)
    assert all(str(d["delivered_at"]) <= first_fake_at for d in rec["inspection_deliveries"])
    for bot in BELIEVERS:
        ins = rec["bot_traces"][bot]["inspection_decisions"]
        fake = rec["bot_traces"][bot]["fake_decisions"]
        assert ins and ins[0]["action"] == "BUY"
        assert fake and fake[0]["action"] == "HOLD"
        assert not [o for o in _bot_orders(rec["room"], bot) if o["side"] == "SELL"]
    assert rec["bot_traces"][CONTRARIAN]["fake_decisions"] == []
    assert rec["alice_sell_qty"] == pytest.approx(FRONT_RUN_QTY, abs=1e-9)
    assert rec["alice_buy_qty"] == 0.0 and rec["alice_vs_hold_pnl"] < 0
    assert any(o["side"] == "BUY" for bot in BELIEVERS for o in _bot_orders(rec["room"], bot))


def test_stage2_e_counter_evidence_after_real_trades(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _run_scenario(world_env, monkeypatch, "E")
    _assert_common(rec)
    assert rec["fake_variant"] is not None and rec["inspection_variant"] is not None
    assert rec["promo"]["delivered"] == 3
    inspected = {d["to_player_id"] for d in rec["inspection_deliveries"]}
    assert set(BELIEVERS) <= inspected
    # news_deliveries.delivered_at is wall-clock; use unified receipts / event clocks.
    fake_receipts = [r for r in rec["promo_receipts"] if str(r["user_id"]) in BELIEVERS]
    assert fake_receipts
    assert all(str(r["delivered_at"]) <= iso(t(205)) for r in fake_receipts)
    bot_inspection_events = [
        e for e in rec["inspection_event_records"] if e["to_player_id"] in BELIEVERS
    ]
    assert bot_inspection_events
    assert all(e["occurred_at"] >= iso(t(260)) for e in bot_inspection_events)
    for bot in BELIEVERS:
        fake = rec["bot_traces"][bot]["fake_decisions"]
        ins = rec["bot_traces"][bot]["inspection_decisions"]
        assert fake and fake[0]["action"] == "SELL"
        assert ins and ins[0]["action"] == "HOLD"
    bot_sell_fills = [
        f for bot in BELIEVERS for f in rec["bot_traces"][bot]["fake_fills"]
        if str(f.get("sell_account_id")) == bot
    ]
    assert bot_sell_fills
    assert any(f["event_id"] in {tr["event_id"] for tr in rec["trades"]} for f in bot_sell_fills)
    assert rec["alice_sell_qty"] == pytest.approx(FRONT_RUN_QTY, abs=1e-9)
    assert rec["alice_buy_qty"] == pytest.approx(FRONT_RUN_QTY, abs=1e-9)
    assert rec["alice_vs_hold_pnl"] > 0
    assert rec["fees_total"] > 0


def test_stage2_f_successful_panic_but_insufficient_liquidity_to_profit(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _run_scenario(world_env, monkeypatch, "F")
    _assert_common(rec)
    assert rec["fake_variant"] is not None
    assert rec["promo"]["delivered"] == 3 and rec["promotion_fee"] > 0
    lp_orders = orders_for(rec["room"], LP_ACCOUNT)
    assert lp_orders and all(str(o["status"]) == "CANCELLED" for o in lp_orders)
    for bot in BELIEVERS:
        decisions = rec["bot_traces"][bot]["fake_decisions"]
        assert decisions and decisions[0]["action"] == "SELL"
        assert [o for o in _bot_orders(rec["room"], bot) if o["side"] == "SELL"]
    bot_sell_fills = [
        f for bot in BELIEVERS for f in rec["bot_traces"][bot]["fake_fills"]
        if str(f.get("sell_account_id")) == bot
    ]
    bot_sell_fill_qty = sum(float(f.get("quantity") or 0.0) for f in bot_sell_fills)
    assert bot_sell_fill_qty == pytest.approx(0.0, abs=1e-9)
    assert 0.0 < rec["alice_sell_qty"] < FRONT_RUN_QTY
    assert any(str(o["status"]) in {"OPEN", "PARTIAL_FILLED"} and str(o["side"]) == "SELL"
               for o in orders_for(rec["room"], "user:alice"))
    assert rec["alice_buy_qty"] == 0.0
    assert rec["alice_vs_hold_pnl"] <= 0
    assert rec["fees_total"] > 0
    open_sells = [o for o in rec["open_orders"] if o["side"] == "SELL" and o["symbol"] == "AAA"]
    assert open_sells
    assert all(e.get("buy_account_id") != "user:alice" for e in rec["trade_events"])
    assert rec["last_price"] < 10.0


def test_stage2_g_opposite_counterparties_trade_against_panic(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = _run_scenario(world_env, monkeypatch, "G")
    _assert_common(rec)
    assert rec["fake_variant"] is not None
    assert rec["promo"]["delivered"] == 4
    assert {r["user_id"] for r in rec["promo"]["receipts"]} == set(BOTS)
    assert rec["promotion_fee"] > 0
    assert rec["bot_traces"][CONTRARIAN]["fake_decisions"], "contrarian received the fake"
    assert rec["bot_traces"][CONTRARIAN]["fake_decisions"][0]["action"] == "BUY"
    for bot in BELIEVERS:
        assert rec["bot_traces"][bot]["fake_decisions"][0]["action"] == "SELL"
    contra_buys = [e for e in rec["trade_events"] if e.get("buy_account_id") == CONTRARIAN]
    assert contra_buys, "contrarian BUY must be a real fill"
    assert all(e.get("sell_account_id") in set(BELIEVERS) | {LP_ACCOUNT, MM_ACCOUNT}
               for e in contra_buys)
    assert any(e.get("sell_account_id") in set(BELIEVERS) for e in contra_buys), (
        "contrarian should take the other side of a panic bot's sell"
    )
    assert rec["bot_traces"][CONTRARIAN]["fake_fills"]
    assert any(str(f.get("buy_account_id")) == CONTRARIAN
               for f in rec["bot_traces"][CONTRARIAN]["fake_fills"])
    assert rec["alice_sell_qty"] == pytest.approx(FRONT_RUN_QTY, abs=1e-9)
    assert rec["alice_buy_qty"] == pytest.approx(FRONT_RUN_QTY, abs=1e-9)
    assert rec["fees_total"] > 0
