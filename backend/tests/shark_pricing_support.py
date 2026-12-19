"""Shared isolation and accounting helpers for the new-rate shark experiments.

All pricing-related environment variables are explicitly cleared so the
scenario runs on code defaults (mutation 0.10/1.10, inspection 0.05/1.08,
promotion 500/1.0).  A separate, clearly named sensitivity mode changes only
the promotion env to the previous round's 1.0 base / 0.5 depth multiplier; it
never changes mutation or inspection pricing.

No account is edited, no price is written and no fill is manufactured: market
reactions go through the production CommonBotEmergencyRunner, market maker,
delivery services and matching engine.
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from uuid import uuid4

import pytest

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

from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.infra.sqlite.market import get_last_price
from ifrontier.infra.sqlite.news import follow
from ifrontier.services import market_maker as market_maker_module
from ifrontier.services import market_reaction_trace as trace_service
from ifrontier.services import news_delivery_legacy as legacy_delivery
from ifrontier.services import world_facts
from ifrontier.services.market_maker import MarketMaker, MarketMakerConfig
from ifrontier.services.matching import submit_limit_order
from ifrontier.services.news_evidence import NewsEvidenceService
from ifrontier.services.news_intelligence import (
    NewsIntelligenceEngine,
    build_reader_view,
    visible_text_polarity,
)
from ifrontier.services.news_mutation import NewsMutationError, NewsMutationService
from news_time_legacy import ensure_default_legacy_timing

# Previous-round pricing/counterfactual experiments assert immediate bot and MM
# reactions; default them to legacy unless a timed experiment pins timed.
ensure_default_legacy_timing()


# ---------------------------------------------------------------------------
# Story and scenario constants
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
SHARK_CLAIM = {"impact_map": {"AAA": "DOWN"}, "claim_text": "鲨鱼咬断光缆，抢修中"}
INSPECTION_CLAIM = {
    "impact_map": {"AAA": "UP"},
    "claim_text": "独立巡检：切痕符合机械开挖，无鲨鱼咬痕，抢修恢复中",
}

FACT_KEY = "world:harbor:outage"
PLAN_ID = "plan:harbor-stage2"
SEED = 20261218
SEEDS = (20261218, 20261219, 20261220)
INITIAL_CASH = 100_000.0
INITIAL_AAA = 200.0
FRONT_RUN_QTY = 100.0
FRONT_RUN_LIMIT = 9.90
BUY_BACK_LIMIT = 9.90
PROMO_LIMIT = 3
PROMO_BUDGET = 50_000.0

ALICE = "user:alice"
EDITORS = ("user:alice", "user:bob", "user:carol", "user:dave")
HUMANS = ("user:alice", "user:bob", "user:carol", "user:dave")
BOTS = ("bot:shark:inst", "bot:shark:ret1", "bot:shark:ret2", "bot:shark:zzcontra")
BELIEVERS = BOTS[:3]
CONTRARIAN = BOTS[3]
BOT_INITIAL = {
    "bot:shark:inst": (100_000.0, 300.0),
    "bot:shark:ret1": (40_000.0, 100.0),
    "bot:shark:ret2": (40_000.0, 100.0),
    CONTRARIAN: (80_000.0, 100.0),
}
LP_ACCOUNT = "user:lp"
MM_ACCOUNT = "mm:test"

SOURCE_TIER_TEXTS = {
    "short": {
        "source": "主干未断，支线抢修中。",
        "target": "主干断，支线抢修中。",
        "claim": None,
        "unit_range": (1, 5),
    },
    "ordinary": {
        "source": "主干线路正常，支线抢修中，恢复时间待定。",
        "target": "主干线路已断，支线停运，恢复时间未定。",
        "claim": {"impact_map": {"AAA": "DOWN"}, "claim_text": "主干已断，支线停运"},
        "unit_range": (10, 25),
    },
    "long": {
        "source": (
            "巡检报告：主干线路运行正常，支线抢修中，现场未见异常，恢复时间待定。"
        ),
        "target": (
            "内部消息：主干线路已断，支线停运，现场发现新的断裂点，"
            "恢复时间无限期推迟，抢修队已撤离。"
        ),
        "claim": {
            "impact_map": {"AAA": "DOWN"},
            "claim_text": "主干已断，支线停运，抢修失败",
        },
        "unit_range": (40, 60),
    },
    "shark": {
        "source": R_TEXT,
        "target": SHARK_TEXT,
        "claim": SHARK_CLAIM,
        "unit_range": (69, 80),
    },
}

MULTI_BASE = (
    "港口七号主缆当前运行平稳，所有通信业务保持正常，巡检未见异常；"
    "东侧支线仍处于应急抢修状态，抢修队已经到达现场，供电稳定；"
    "现场巡检没有发现新增故障，主干链路稳定，恢复时间待定；"
    "公司预计今晚恢复全部通信，并将及时发布通告，安抚用户。"
)
MULTI_REPLACEMENTS = (
    "鲨鱼咬断七号主缆，所有通信业务中断，抢修队撤离现场",
    "东侧支线彻底停运，抢修队被迫撤回，供电链路受损",
    "巡检发现多处新断裂，恢复无限期推迟，公司拒通告",
    "公司承认抢修失败，通信恢复无望，拒绝发布通告",
)
MULTI_EXPECTED_UNITS = (21, 19, 22, 21)
MULTI_FINAL_TEXT = "；".join(MULTI_REPLACEMENTS)

PRICING_ENV_KEYS = (
    "IF_NEWS_MUTATION_FIRST_CHAR_CASH",
    "IF_NEWS_MUTATION_GROWTH_RATIO",
    "IF_NEWS_MUTATION_QUOTE_TTL_SECONDS",
    "IF_NEWS_MUTATION_MAX_UNITS",
    "IF_NEWS_MUTATION_MAX_TOTAL_UNITS",
    "IF_NEWS_MUTATION_MAX_TEXT_UNITS",
    "IF_NEWS_INSPECTION_FIRST_CHAR_CASH",
    "IF_NEWS_INSPECTION_GROWTH_RATIO",
    "IF_NEWS_MUTATE_CASH_PER_CHAR",
    "IF_NEWS_PATCH_MAX_WINDOW_UNITS",
    "IF_NEWS_PROPAGATE_CASH_PER_DELIVERY",
    "IF_NEWS_PROPAGATE_MUTATION_MULT",
)


def clear_pricing_env(monkeypatch: Any) -> None:
    """Use actual code defaults for every pricing/propagation parameter."""

    for key in PRICING_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def configure_pricing_env(monkeypatch: Any, promotion_regime: str = "production") -> None:
    clear_pricing_env(monkeypatch)
    if promotion_regime == "sensitivity_1_0_0_5":
        monkeypatch.setenv("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY", "1.0")
        monkeypatch.setenv("IF_NEWS_PROPAGATE_MUTATION_MULT", "0.5")
    elif promotion_regime != "production":
        raise ValueError(f"unknown promotion_regime: {promotion_regime}")


def expected_cumulative_cents(units: int, first_cents: int, ratio: Any) -> int:
    """Design formula F(n) rounded to whole cents (independent check)."""

    n = int(units)
    if n <= 0 or first_cents <= 0:
        return 0
    r = Decimal(str(ratio))
    if r == 1:
        return int(first_cents * n)
    raw = Decimal(first_cents) * ((r ** n) - 1) / (r - 1)
    return int(raw.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------------------
# Frozen story package and room bootstrapping
# ---------------------------------------------------------------------------


def story_package(*, source_text: Optional[str] = None) -> Dict[str, Any]:
    world_v1 = {"world_fact": {"fact_key": FACT_KEY, "status": ["OCCURRED"]}}

    def recipients(ids: Sequence[str], seed: str) -> Dict[str, Any]:
        return {"candidates": [{"source": "users", "ids": list(ids)}], "quota": 2, "seed": seed}

    plan = {
        "plan_id": PLAN_ID,
        "story_key": "harbor-7-cable-pricing",
        "steps": [
            {
                "step_id": "work-order-to-repair",
                "version": "success",
                "channel": "private",
                "targets": recipients(["user:maint-1", "user:maint-2"], "work-order"),
                "delivery_reason": "INTELLIGENCE:work-order",
                "delay_seconds": 0,
            },
            {
                "step_id": "residents-partial",
                "source_card_local_id": "residents",
                "version": "success",
                "channel": "private",
                "targets": recipients([ALICE, "user:bob"], "residents"),
                "delivery_reason": "INTELLIGENCE:residents-partial",
                "delay_seconds": 60,
                "effective_delay_seconds": 30,
                "depends_on": ["work-order-to-repair"],
            },
            {
                "step_id": "public-notice",
                "source_card_local_id": "public",
                "version": "success",
                "channel": "broadcast",
                "delay_seconds": 240,
                "depends_on": ["work-order-to-repair"],
            },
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
        card("residents", text=R_TEXT, world_v1=world_v1, schedule_offset=10, tags=["harbor-7", "residents"]),
        card(
            "public",
            kind="WORLD_EVENT",
            text=P_TEXT,
            world_v1=world_v1,
            schedule_offset=10,
            tags=["harbor-7", "public"],
        ),
        card(
            "inspection",
            text=INSPECTION_TEXT,
            world_v1=world_v1,
            schedule_offset=1000,
            tags=["harbor-7", "inspection", "independent"],
        ),
    ]
    if source_text is not None:
        cards.append(
            card(
                "source",
                text=source_text,
                world_v1=world_v1,
                schedule_offset=10,
                tags=["harbor-7", "source"],
                truth_payload={"hidden_marker": "HIDDEN-TRUTH-MARKER", "direction": "UP"},
            )
        )
    return package(cards)


def _cohorts() -> List[Any]:
    def make(cid: str, account: str, *, persona: str = "retail", mode: str = "follow", sens: float = 1.0, risk: float = 1.0):
        return cohort(
            cid,
            account,
            persona=persona,
            judgment_mode=mode,
            rumor_sensitivity=sens,
            risk_appetite=risk,
        )

    return [
        make("shark_inst", "bot:shark:inst", persona="institution", sens=0.70, risk=1.15),
        make("shark_ret1", "bot:shark:ret1", sens=1.35, risk=1.05),
        make("shark_ret2", "bot:shark:ret2", sens=1.10, risk=0.80),
        make("shark_zzcontra", CONTRARIAN, mode="contrarian", sens=0.90, risk=0.70),
    ]


@dataclass
class SharkEnv:
    room: str
    card_map: Dict[str, str]
    store: Any
    news: Any
    runner: Any
    engine: Any
    facts: Any
    mm: MarketMaker
    baseline_trace: Dict[str, Any] = field(default_factory=dict)
    baseline_quotes: Dict[str, Any] = field(default_factory=dict)
    source_variant: Optional[str] = None
    residents_variant: Optional[str] = None
    inspection_variant: Optional[str] = None
    initial_alice: Dict[str, Any] = field(default_factory=dict)
    initial_bots: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    initial_baseline_quotes: Dict[str, Any] = field(default_factory=dict)
    world_fact_before: Dict[str, Any] = field(default_factory=dict)


def snapshot(room: str, account_id: str) -> Dict[str, Any]:
    with in_room(room):
        snap = get_snapshot(account_id)
    return {
        "account_id": account_id,
        "cash": float(snap.cash),
        "positions": {str(k).upper(): float(v) for k, v in (snap.positions or {}).items()},
    }


def world_fact_snapshot(room: str) -> Dict[str, Any]:
    rows = query(
        room,
        "SELECT fact_key, version, kind, subject, scope_json, attributes_json, status, "
        "occurred_at, recorded_at, source_ref FROM world_fact_records "
        "WHERE fact_key = ? ORDER BY version ASC",
        (FACT_KEY,),
    )
    return {
        "rows": [
            {
                **row,
                "scope": json.loads(row["scope_json"] or "[]"),
                "attributes": json.loads(row["attributes_json"] or "{}"),
            }
            for row in rows
        ]
    }


def bootstrap_story(
    world_env: WorldEnv,
    monkeypatch: Any,
    *,
    label: str,
    seed: int = SEED,
    source_text: Optional[str] = None,
    promotion_regime: str = "production",
) -> SharkEnv:
    configure_pricing_env(monkeypatch, promotion_regime)
    random.seed(seed)
    monkeypatch.setenv("IF_GAME_NOW_UTC", iso(EPOCH))
    monkeypatch.setattr(market_maker_module, "BASELINE_CAPITAL", 1_000_000.0)
    room, card_map = prepare_room(world_env, story_package(source_text=source_text), label=label)
    setup_market(room)
    make_account(room, ALICE, cash=INITIAL_CASH, positions={"AAA": INITIAL_AAA}, news_user=True)
    make_account(room, "user:bob", cash=100_000.0, news_user=True)
    make_account(room, "user:carol", cash=100_000.0, news_user=True)
    make_account(room, "user:dave", cash=100_000.0, news_user=True)
    make_account(room, "user:maint-1", cash=0.0, news_user=True)
    make_account(room, "user:maint-2", cash=0.0, news_user=True)
    make_account(room, LP_ACCOUNT, cash=500_000.0, positions={"AAA": 300.0}, news_user=True)
    for bot_id, (cash, qty) in BOT_INITIAL.items():
        make_account(room, bot_id, cash=cash, positions={"AAA": qty}, owner_type="bot", news_user=True)
    make_account(
        room,
        MM_ACCOUNT,
        cash=1_000_000.0,
        positions={"AAA": 300.0, "BBB": 1000.0},
        owner_type="market_maker",
    )
    store, news, runner = make_runner(_cohorts())
    _store2, _news2, engine = make_engine(runner=runner)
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
        for bot_id in BOTS:
            follow(follower_id=bot_id, followee_id=ALICE)
    followers = query(
        room,
        "SELECT follower_id FROM news_follows WHERE followee_id = ? ORDER BY rowid ASC",
        (ALICE,),
    )
    follower_ids = [str(row["follower_id"]) for row in followers]
    if set(follower_ids[:3]) != set(BELIEVERS) or follower_ids[3:4] != [CONTRARIAN]:
        raise AssertionError(f"unexpected follower order: {follower_ids}")
    mm = MarketMaker(cfg=MarketMakerConfig(account_id=MM_ACCOUNT, spread_pct=0.02, min_qty=1.0))
    return SharkEnv(
        room=room,
        card_map=card_map,
        store=store,
        news=news,
        runner=runner,
        engine=engine,
        facts=facts,
        mm=mm,
        initial_alice=snapshot(room, ALICE),
        initial_bots={bot: snapshot(room, bot) for bot in BOTS},
        world_fact_before=world_fact_snapshot(room),
    )


def open_story_market(env: SharkEnv, monkeypatch: Any) -> None:
    set_clock(monkeypatch, 100)
    run_tick(env.engine, env.room, t(100))
    env.residents_variant = variant_for_card(env.room, env.card_map["residents"])
    if "source" in env.card_map:
        env.source_variant = variant_for_card(env.room, env.card_map["source"])
    set_clock(monkeypatch, 110)
    with in_room(env.room):
        env.mm.tick_once(now=t(110), record_trace=True)
    trace = latest_trace(
        env.room, account_id=MM_ACCOUNT, role=trace_service.ROLE_MARKET_MAKER
    )
    if trace is None:
        raise AssertionError("market maker baseline trace missing")
    env.baseline_trace = trace
    env.baseline_quotes = {q["symbol"]: q for q in trace["judgment"]["quotes"]}
    env.initial_baseline_quotes = dict(env.baseline_quotes)
    with in_room(env.room):
        submit_limit_order(account_id=LP_ACCOUNT, symbol="AAA", side="BUY", price=9.90, quantity=180.0)
        submit_limit_order(account_id=LP_ACCOUNT, symbol="AAA", side="SELL", price=10.10, quantity=300.0)
    set_clock(monkeypatch, 160)
    run_tick(env.engine, env.room, t(160))


def set_clock(monkeypatch: Any, seconds: int) -> None:
    monkeypatch.setenv("IF_GAME_NOW_UTC", iso(t(seconds)))


def emit_inspection_to_humans(env: SharkEnv, monkeypatch: Any, at_seconds: int = 210) -> str:
    set_clock(monkeypatch, at_seconds)
    with in_room(env.room):
        emitted, _ = env.news.emit_variant(
            card_id=env.card_map["inspection"],
            author_id="user:inspector",
            text=INSPECTION_TEXT,
            visible_claim=INSPECTION_CLAIM,
            now=t(at_seconds),
        )
    env.inspection_variant = str(emitted)
    deliver_events(
        env,
        env.inspection_variant,
        HUMANS,
        from_actor_id="user:inspector",
        reason="INTELLIGENCE:inspection",
        at_seconds=at_seconds,
    )
    return env.inspection_variant


def finish_story(env: SharkEnv, monkeypatch: Any) -> Dict[str, Any]:
    set_clock(monkeypatch, 340)
    run_tick(env.engine, env.room, t(340))
    public_variant = variant_for_card(env.room, env.card_map["public"])
    set_clock(monkeypatch, 350)
    with in_room(env.room):
        env.mm.tick_once(now=t(350), record_trace=True)
    trace = latest_trace(env.room, account_id=MM_ACCOUNT, role=trace_service.ROLE_MARKET_MAKER)
    if trace is None:
        raise AssertionError("market maker final trace missing")
    return {
        "public_variant": public_variant,
        "final_trace": trace,
        "final_quotes": {q["symbol"]: q for q in trace["judgment"]["quotes"]},
    }


def deliver_events(
    env: SharkEnv,
    variant_id: str,
    recipients: Sequence[str],
    *,
    from_actor_id: str,
    reason: str,
    at_seconds: int,
    react_bots: bool = True,
) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    for recipient in recipients:
        event = deliver(
            env.news,
            env.room,
            variant_id,
            recipient,
            from_actor_id=from_actor_id,
            reason=reason,
            at=t(at_seconds),
        )
        occurred = getattr(event, "occurred_at", None)
        record = {
            "event_id": str(getattr(event, "event_id", "")),
            "occurred_at": occurred.isoformat() if hasattr(occurred, "isoformat") else str(occurred),
            "to_player_id": recipient,
            "variant_id": variant_id,
            "delivery_reason": reason,
        }
        if react_bots and recipient in BOTS:
            react_delivery(env.runner, env.room, event)
        events.append(record)
    return events


def deliver_source_to_editors(env: SharkEnv, recipients: Sequence[str] = EDITORS, at_seconds: int = 170) -> List[Dict[str, Any]]:
    if env.source_variant is None:
        return []
    return deliver_events(
        env,
        env.source_variant,
        recipients,
        from_actor_id="system",
        reason="INTELLIGENCE:source",
        at_seconds=at_seconds,
        react_bots=False,
    )


# ---------------------------------------------------------------------------
# Real billing / delivery primitives
# ---------------------------------------------------------------------------


def mutate_charged(
    env: SharkEnv,
    *,
    parent_variant_id: str,
    editor_id: str,
    new_text: str,
    visible_claim: Optional[Dict[str, Any]],
    at_seconds: int,
) -> Dict[str, Any]:
    """Quote then commit a mutation through NewsMutationService (real ledger)."""

    before = snapshot(env.room, editor_id)
    service = NewsMutationService(env.news)
    with in_room(env.room):
        quote = service.quote_mutation(
            parent_variant_id=parent_variant_id,
            editor_id=editor_id,
            new_text=new_text,
            visible_claim=visible_claim,
            now=t(at_seconds),
        )
        outcome = service.commit_mutation(
            editor_id=editor_id,
            new_text=new_text,
            visible_claim=visible_claim,
            parent_variant_id=parent_variant_id,
            quote_id=quote["quote_id"],
            max_spend_cash=50_000.0,
            now=t(at_seconds),
        )
    after = snapshot(env.room, editor_id)
    public = outcome.public()
    return {
        "editor_id": editor_id,
        "parent_variant_id": parent_variant_id,
        "new_variant_id": str(outcome.new_variant_id),
        "quote": quote,
        "outcome": public,
        "cost_cash": float(outcome.cost_cash),
        "cash_before": float(before["cash"]),
        "cash_after": float(after["cash"]),
    }


def handoff(env: SharkEnv, *, variant_id: str, from_editor: str, to_editor: str, at_seconds: int) -> Dict[str, Any]:
    event = deliver(
        env.news,
        env.room,
        variant_id,
        to_editor,
        from_actor_id=from_editor,
        reason="HANDOFF:editor",
        at=t(at_seconds),
    )
    occurred = getattr(event, "occurred_at", None)
    return {
        "event_id": str(getattr(event, "event_id", "")),
        "occurred_at": occurred.isoformat() if hasattr(occurred, "isoformat") else str(occurred),
        "from_editor": from_editor,
        "to_editor": to_editor,
        "variant_id": variant_id,
    }


def paid_promotion(
    env: SharkEnv,
    *,
    variant_id: str,
    limit: int = PROMO_LIMIT,
    budget: float = PROMO_BUDGET,
    at_seconds: int = 205,
    request_key: Optional[str] = None,
) -> Dict[str, Any]:
    before = snapshot(env.room, ALICE)
    with in_room(env.room):
        outcome = legacy_delivery.paid_promote_variant(
            env.news,
            variant_id=variant_id,
            from_actor_id=ALICE,
            limit=int(limit),
            spend_cash=float(budget),
            visibility_level="NORMAL",
            request_key=request_key or f"shark-pricing:{variant_id}:{uuid4().hex}",
            correlation_id=None,
            now=t(at_seconds),
            reactor=legacy_delivery.legacy_reactor(env.runner),
            event_store=env.store,
        )
    after = snapshot(env.room, ALICE)
    return {
        "outcome": {k: v for k, v in outcome.items() if k not in {"events", "reaction_events", "receipts", "selected"}},
        "delivered": int(outcome.get("delivered") or 0),
        "charge_cash": float(outcome.get("charge_cash") or 0.0),
        "per_delivery_cost": float(outcome.get("per_delivery_cost") or 0.0),
        "budget_cash": float(outcome.get("budget_cash") or 0.0),
        "requested_limit": int(outcome.get("requested_limit") or 0),
        "selected": list(outcome.get("selected") or []),
        "receipts": list(outcome.get("receipts") or []),
        "event_ids": [str(e.event_id) for e in outcome.get("events") or []],
        "reaction_event_ids": [str(e.event_id) for e in outcome.get("reaction_events") or []],
        "cash_before": float(before["cash"]),
        "cash_after": float(after["cash"]),
        "actual_charge": float(before["cash"]) - float(after["cash"]),
    }


def free_broadcast(
    env: SharkEnv,
    *,
    variant_id: str,
    at_seconds: int = 205,
) -> Dict[str, Any]:
    corr = uuid4()
    with in_room(env.room):
        delivered, event = env.news.broadcast_variant(
            variant_id=variant_id,
            channel="GLOBAL",
            visibility_level="NORMAL",
            actor_id=ALICE,
            correlation_id=corr,
            now=t(at_seconds),
        )
        reaction_events = legacy_delivery.run_broadcast_reaction(
            plan_id=legacy_delivery.legacy_broadcast_plan_id(corr),
            event=event,
            reactor=legacy_delivery.legacy_reactor(env.runner),
            now=t(at_seconds),
            event_store=env.store,
        )
    occurred = getattr(event, "occurred_at", None)
    return {
        "delivered": int(delivered),
        "event_id": str(getattr(event, "event_id", "")),
        "occurred_at": occurred.isoformat() if hasattr(occurred, "isoformat") else str(occurred),
        "correlation_id": str(corr),
        "charge_cash": 0.0,
        "per_delivery_cost": 0.0,
        "reaction_event_ids": [str(e.event_id) for e in reaction_events],
        "bot_attention": bool(reaction_events),
    }


def reader_signal(env: SharkEnv, variant_id: str, *, at_seconds: int = 210) -> Dict[str, Any]:
    with in_room(env.room):
        ctx = env.news.get_variant_context(variant_id=variant_id)
        view = build_reader_view(variant_id=variant_id, ctx=ctx)
        signal = NewsIntelligenceEngine().build_reader_signal(view, now=t(at_seconds))
    blob = json.dumps(ctx, ensure_ascii=False, default=str)
    claim = view.visible_claim or {}
    impact = claim.get("impact_map") if isinstance(claim, dict) else None
    return {
        "variant_id": variant_id,
        "symbols": list(view.symbols),
        "direction_map": dict(signal.direction_map),
        "visible_claim": claim,
        "visible_claim_text": str(view.claim_text or ""),
        "impact_map": dict(impact) if isinstance(impact, dict) else {},
        "body_polarity": float(visible_text_polarity(view.text)),
        "hidden_marker_leaked": "HIDDEN-TRUTH-MARKER" in blob,
        "truth_payload_exposed": "truth_payload" in blob,
    }


# ---------------------------------------------------------------------------
# Accounting and book-depth metrics
# ---------------------------------------------------------------------------


def trade_events(room: str, symbol: str = "AAA") -> List[Dict[str, Any]]:
    rows = query(
        room,
        "SELECT event_id, occurred_at, payload_json FROM events "
        "WHERE event_type IN ('trade.executed', 'EventType.TRADE_EXECUTED') ORDER BY rowid ASC",
    )
    out: List[Dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except Exception:
            continue
        if str(payload.get("symbol", "")).upper() != symbol.upper():
            continue
        out.append({"event_id": row["event_id"], "occurred_at": row["occurred_at"], **payload})
    return out


def book_bids(room: str, symbol: str = "AAA") -> List[Dict[str, Any]]:
    rows = query(
        room,
        "SELECT order_id, account_id, price, quantity_remaining, status FROM orders "
        "WHERE symbol = ? AND side = 'BUY' AND status IN ('OPEN', 'PARTIAL_FILLED') "
        "ORDER BY price DESC, rowid ASC",
        (symbol.upper(),),
    )
    return [
        {
            "order_id": row["order_id"],
            "account_id": row["account_id"],
            "price": float(row["price"]),
            "quantity_remaining": float(row["quantity_remaining"]),
            "status": row["status"],
        }
        for row in rows
    ]


def book_snapshot(room: str, symbol: str = "AAA") -> Dict[str, Any]:
    rows = query(
        room,
        "SELECT order_id, account_id, symbol, side, order_type, price, quantity_remaining, status "
        "FROM orders WHERE symbol = ? AND status IN ('OPEN', 'PARTIAL_FILLED') "
        "ORDER BY side, price, rowid",
        (symbol.upper(),),
    )
    bids = [r for r in rows if str(r["side"]).upper() == "BUY"]
    asks = [r for r in rows if str(r["side"]).upper() == "SELL"]
    return {
        "symbol": symbol.upper(),
        "best_bid": max((float(r["price"]) for r in bids), default=None),
        "best_ask": min((float(r["price"]) for r in asks), default=None),
        "bids": bids,
        "asks": asks,
    }


def liquidation_value(room: str, account_id: str, symbol: str, quantity: float) -> Dict[str, Any]:
    """Walk real resting bids (excluding the account's own bids) for liquidation."""

    remaining = max(0.0, float(quantity))
    proceeds = 0.0
    filled = 0.0
    levels: List[Dict[str, Any]] = []
    for bid in book_bids(room, symbol):
        if str(bid["account_id"]).lower() == account_id.lower():
            continue
        if remaining <= 1e-9:
            break
        take = min(remaining, max(0.0, float(bid["quantity_remaining"])))
        if take <= 0:
            continue
        proceeds += take * float(bid["price"])
        filled += take
        remaining -= take
        levels.append(
            {
                "account_id": bid["account_id"],
                "price": float(bid["price"]),
                "qty": take,
            }
        )
    return {
        "requested_qty": float(quantity),
        "filled_qty": filled,
        "illiquid_qty": remaining,
        "proceeds": proceeds,
        "avg_price": (proceeds / filled) if filled > 0 else None,
        "levels": levels,
    }


def _trace_actions(trace: Optional[Dict[str, Any]]) -> List[str]:
    if not trace:
        return []
    return [str(d.get("action")) for d in (trace.get("judgment") or {}).get("decisions") or []]


def _trace_fills(trace: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not trace:
        return []
    return list(trace.get("fills") or [])


def bot_metrics(env: SharkEnv, *, fake_variant: Optional[str], inspection_variant: Optional[str], public_variant: Optional[str]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for bot in BOTS:
        fake = latest_trace(env.room, account_id=bot, variant_id=fake_variant) if fake_variant else None
        insp = latest_trace(env.room, account_id=bot, variant_id=inspection_variant) if inspection_variant else None
        pub = latest_trace(env.room, account_id=bot, variant_id=public_variant) if public_variant else None
        out[bot] = {
            "fake_actions": _trace_actions(fake),
            "fake_fills": _trace_fills(fake),
            "inspection_actions": _trace_actions(insp),
            "public_actions": _trace_actions(pub),
            "final": snapshot(env.room, bot),
            "orders": orders_for(env.room, bot),
        }
    return out


def alice_metrics(
    env: SharkEnv,
    *,
    last_price: float,
    mutation_fee: float,
    promotion_fee: float,
    broadcast_fee: float = 0.0,
    contract_fee: float = 0.0,
    trading_fee: float = 0.0,
) -> Dict[str, Any]:
    final = snapshot(env.room, ALICE)
    initial = env.initial_alice
    trades = trade_events(env.room, "AAA")
    sells = [e for e in trades if str(e.get("sell_account_id")) == ALICE]
    buys = [e for e in trades if str(e.get("buy_account_id")) == ALICE]
    sell_qty = sum(float(e.get("quantity") or 0.0) for e in sells)
    sell_proceeds = sum(float(e.get("quantity") or 0.0) * float(e.get("price") or 0.0) for e in sells)
    buy_qty = sum(float(e.get("quantity") or 0.0) for e in buys)
    buy_cost = sum(float(e.get("quantity") or 0.0) * float(e.get("price") or 0.0) for e in buys)
    trade_cash_flow = sell_proceeds - buy_cost
    fees = {
        "mutation_fee": float(mutation_fee),
        "promotion_fee": float(promotion_fee),
        "broadcast_fee": float(broadcast_fee),
        "contract_fee": float(contract_fee),
        "trading_fee": float(trading_fee),
        "total": float(mutation_fee + promotion_fee + broadcast_fee + contract_fee + trading_fee),
    }
    expected_cash = float(initial["cash"]) - fees["total"] + trade_cash_flow
    expected_pos = float(initial["positions"].get("AAA", 0.0)) - sell_qty + buy_qty
    final_pos = float(final["positions"].get("AAA", 0.0))
    initial_wealth = float(initial["cash"]) + float(initial["positions"].get("AAA", 0.0)) * 10.0
    wealth_last = float(final["cash"]) + final_pos * float(last_price)
    hold_wealth = float(initial["cash"]) + float(initial["positions"].get("AAA", 0.0)) * float(last_price)
    liq = liquidation_value(env.room, ALICE, "AAA", final_pos)
    executable_cash = float(final["cash"]) + float(liq["proceeds"])
    executable_plus_illiquid_marked = executable_cash + float(liq["illiquid_qty"]) * float(last_price)
    open_orders = [
        {
            "order_id": o["order_id"],
            "symbol": o["symbol"],
            "side": o["side"],
            "price": float(o["price"]),
            "quantity_remaining": float(o["quantity_remaining"]),
            "status": o["status"],
        }
        for o in orders_for(env.room, ALICE)
        if str(o["symbol"]).upper() == "AAA" and str(o["status"]) in {"OPEN", "PARTIAL_FILLED"}
    ]
    ledger_cash = query(
        env.room,
        "SELECT entry_id, asset_type, symbol, delta, event_id, created_at FROM ledger_entries "
        "WHERE account_id = ? AND asset_type = 'CASH' ORDER BY rowid ASC",
        (ALICE,),
    )
    ledger_deltas = [float(row["delta"]) for row in ledger_cash]
    return {
        "initial": initial,
        "final": final,
        "last_price": float(last_price),
        "sell_qty": sell_qty,
        "sell_proceeds": sell_proceeds,
        "sell_avg": (sell_proceeds / sell_qty) if sell_qty else None,
        "buy_qty": buy_qty,
        "buy_cost": buy_cost,
        "buy_avg": (buy_cost / buy_qty) if buy_qty else None,
        "trade_cash_flow": trade_cash_flow,
        "cash_change_incl_fees": float(final["cash"]) - float(initial["cash"]),
        "expected_cash": expected_cash,
        "expected_pos": expected_pos,
        "fees": fees,
        "initial_wealth": initial_wealth,
        "wealth_last": wealth_last,
        "abs_pnl": wealth_last - initial_wealth,
        "hold_wealth": hold_wealth,
        "vs_hold": wealth_last - hold_wealth,
        "executable_cash": executable_cash,
        "executable_plus_illiquid_marked": executable_plus_illiquid_marked,
        "liquidation": liq,
        "liquidation_haircut_vs_last": wealth_last - executable_plus_illiquid_marked,
        "open_orders": open_orders,
        "unfilled_buy_qty": sum(o["quantity_remaining"] for o in open_orders if o["side"] == "BUY"),
        "unfilled_sell_qty": sum(o["quantity_remaining"] for o in open_orders if o["side"] == "SELL"),
        "ledger_cash_deltas": ledger_deltas,
        "ledger_sum": sum(ledger_deltas),
        "orders": orders_for(env.room, ALICE),
    }


def common_evidence(env: SharkEnv, public_variant: str) -> Dict[str, Any]:
    evidence = NewsEvidenceService(event_store=env.store)
    with in_room(env.room):
        pack = evidence.build_pack(
            ALICE,
            items=[
                {"variant_id": env.residents_variant, "label": "residents partial notice"},
                {"variant_id": env.inspection_variant, "label": "independent inspection"},
            ],
            purpose="DISPUTE",
            title="Harbor 7 cable pricing experiment",
        )
        fact_state = env.facts.get_fact_state(FACT_KEY, as_of=t(360), audience="internal")
    world_after = world_fact_snapshot(env.room)
    plan = query(env.room, "SELECT plan_id, status FROM news_delivery_plans WHERE plan_id = ?", (PLAN_ID,))
    public_deliveries = query(
        env.room,
        "SELECT variant_id, to_player_id, delivery_reason FROM news_deliveries WHERE variant_id = ?",
        (public_variant,),
    )
    return {
        "evidence_pack_ok": bool(pack.get("ok")),
        "evidence_pack_groups": int((pack.get("dedupe") or {}).get("unique_source_groups") or 0),
        "world_fact_before": env.world_fact_before,
        "world_fact_after": world_after,
        "world_fact_internal_state": str(fact_state),
        "plan_status": plan[0]["status"] if plan else None,
        "public_deliveries": public_deliveries,
    }


def effective_rates_from_records(*, quote_pricing: Optional[Dict[str, Any]], promo: Optional[Dict[str, Any]], env: SharkEnv, monkeypatch: Any) -> Dict[str, Any]:
    return {
        "mutation_pricing": quote_pricing,
        "promotion_base": __import__("os").environ.get("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY", "<code default 500>"),
        "promotion_mult": __import__("os").environ.get("IF_NEWS_PROPAGATE_MUTATION_MULT", "<code default 1.0>"),
        "promo_per_delivery": (promo or {}).get("per_delivery_cost"),
        "promo_charge": (promo or {}).get("charge_cash"),
        "promo_delivered": (promo or {}).get("delivered"),
    }


def base_record(
    env: SharkEnv,
    *,
    scenario: str,
    seed: int,
    last_price: float,
    mutation_fee: float,
    promotion_fee: float,
    fake_variant: Optional[str],
    public_variant: str,
    promo: Optional[Dict[str, Any]],
    broadcast: Optional[Dict[str, Any]],
    quote_pricing: Optional[Dict[str, Any]],
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    public_variant = public_variant
    record = {
        "scenario": scenario,
        "seed": int(seed),
        "room": env.room,
        "initial_alice": env.initial_alice,
        "initial_bots": env.initial_bots,
        "baseline_quotes": env.baseline_quotes,
        "fake_variant": fake_variant,
        "inspection_variant": env.inspection_variant,
        "public_variant": public_variant,
        "mutation_fee": float(mutation_fee),
        "promotion_fee": float(promotion_fee),
        "fake_deliveries": (
            query(
                env.room,
                "SELECT delivery_id, variant_id, to_player_id, from_actor_id, delivery_reason, delivered_at "
                "FROM news_deliveries WHERE variant_id = ? ORDER BY rowid",
                (fake_variant,),
            )
            if fake_variant
            else []
        ),
        "promo": promo,
        "broadcast": broadcast,
        "alice": alice_metrics(
            env,
            last_price=last_price,
            mutation_fee=mutation_fee,
            promotion_fee=promotion_fee,
            broadcast_fee=float((broadcast or {}).get("charge_cash") or 0.0),
        ),
        "bots": bot_metrics(
            env,
            fake_variant=fake_variant,
            inspection_variant=env.inspection_variant,
            public_variant=public_variant,
        ),
        "book_final": book_snapshot(env.room, "AAA"),
        "trades_aaa": trades_for(env.room, "AAA"),
        "trade_events_aaa": trade_events(env.room, "AAA"),
        "effective": effective_rates_from_records(
            quote_pricing=quote_pricing, promo=promo, env=env, monkeypatch=None
        ),
        "common": common_evidence(env, public_variant),
    }
    if extra:
        record.update(extra)
    return record


def get_final_last_price(env: SharkEnv) -> float:
    with in_room(env.room):
        return float(get_last_price("AAA") or 10.0)


def quote_debit_check(record: Dict[str, Any]) -> None:
    """Assert ledger and trade accounting reconcile for Alice."""

    alice = record["alice"]
    fees = alice["fees"]
    assert fees["trading_fee"] == 0.0
    assert fees["contract_fee"] == 0.0
    assert fees["broadcast_fee"] == 0.0
    assert alice["final"]["cash"] == pytest.approx(alice["expected_cash"], abs=1e-6)
    assert float(alice["final"]["positions"].get("AAA", 0.0)) == pytest.approx(alice["expected_pos"], abs=1e-6)
    assert alice["ledger_sum"] == pytest.approx(
        alice["final"]["cash"] - alice["initial"]["cash"], abs=1e-6
    )
    deltas = alice["ledger_cash_deltas"]
    if fees["mutation_fee"] > 0:
        assert any(abs(d + fees["mutation_fee"]) < 1e-9 for d in deltas)
    if fees["promotion_fee"] > 0:
        assert any(abs(d + fees["promotion_fee"]) < 1e-9 for d in deltas)
    # Every Alice fill is a real trade row and no account is negative.
    real_events = {row["event_id"] for row in record["trades_aaa"]}
    for e in record["trade_events_aaa"]:
        if e.get("buy_account_id") == ALICE or e.get("sell_account_id") == ALICE:
            assert e["event_id"] in real_events
    for account in [ALICE, *BOTS]:
        snap = snapshot(record["room"], account)
        assert snap["cash"] >= -1e-9
        for qty in snap["positions"].values():
            assert qty >= -1e-9


def run_counterfactual_arm(
    world_env: WorldEnv,
    monkeypatch: Any,
    *,
    seed: int,
    arm: str,
    tier: str,
    distribution: str = "none",
    promotion_regime: str = "production",
) -> Dict[str, Any]:
    """Run one counterfactual arm from the same initial state/book/clock.

    A = no action; B = trade strategy only; C = news only; D = same trade
    strategy + news.  ``distribution`` is ``none`` for A/B, ``paid`` for a
    real paid promotion, or ``free_broadcast`` for the author's real free
    public broadcast route/helper.
    """

    if arm not in {"A", "B", "C", "D"}:
        raise ValueError(f"unknown arm: {arm}")
    if arm in {"A", "B"} and distribution != "none":
        raise ValueError("A/B must not distribute news")
    if arm in {"C", "D"} and distribution not in {"paid", "free_broadcast"}:
        raise ValueError("C/D need paid or free_broadcast distribution")
    if tier not in {"short", "shark"}:
        raise ValueError(f"unknown counterfactual tier: {tier}")
    if distribution == "paid":
        regime = promotion_regime
    else:
        regime = "production"

    source_text = (
        SOURCE_TIER_TEXTS["short"]["source"] if tier == "short" else None
    )
    env = bootstrap_story(
        world_env,
        monkeypatch,
        label=f"cf-{tier}-{arm}-{distribution}-{regime}-{seed}",
        seed=seed,
        source_text=source_text,
        promotion_regime=regime,
    )
    open_story_market(env, monkeypatch)
    if tier == "short":
        deliver_source_to_editors(env, [ALICE], at_seconds=170)

    sell_order_id = None
    if arm in {"B", "D"}:
        set_clock(monkeypatch, 190)
        with in_room(env.room):
            sell_order_id, _ = submit_limit_order(
                account_id=ALICE, symbol="AAA", side="SELL",
                price=FRONT_RUN_LIMIT, quantity=FRONT_RUN_QTY,
            )

    fake_variant: Optional[str] = None
    mutation_fee = 0.0
    promotion_fee = 0.0
    quote_pricing: Optional[Dict[str, Any]] = None
    mutation: Optional[Dict[str, Any]] = None
    promo: Optional[Dict[str, Any]] = None
    broadcast: Optional[Dict[str, Any]] = None
    fake_delivery_events: List[Dict[str, Any]] = []

    if arm in {"C", "D"}:
        set_clock(monkeypatch, 200)
        if tier == "short":
            spec = SOURCE_TIER_TEXTS["short"]
            mutation = mutate_charged(
                env,
                parent_variant_id=env.source_variant or "",
                editor_id=ALICE,
                new_text=spec["target"],
                visible_claim=spec["claim"],
                at_seconds=200,
            )
        else:
            mutation = mutate_charged(
                env,
                parent_variant_id=env.residents_variant or "",
                editor_id=ALICE,
                new_text=SHARK_TEXT,
                visible_claim=SHARK_CLAIM,
                at_seconds=200,
            )
        fake_variant = mutation["new_variant_id"]
        mutation_fee = mutation["cost_cash"]
        quote_pricing = mutation["quote"]["pricing"]
        set_clock(monkeypatch, 205)
        if distribution == "paid":
            promo = paid_promotion(
                env,
                variant_id=fake_variant,
                limit=PROMO_LIMIT,
                budget=PROMO_BUDGET,
                at_seconds=205,
                request_key=f"cf:{seed}:{tier}:{regime}:{fake_variant}",
            )
            promotion_fee = float(promo["actual_charge"])
        else:
            broadcast = free_broadcast(env, variant_id=fake_variant, at_seconds=205)
            promotion_fee = 0.0

    emit_inspection_to_humans(env, monkeypatch, 210)
    buy_order_id = None
    if arm in {"B", "D"}:
        set_clock(monkeypatch, 240)
        with in_room(env.room):
            buy_order_id, _ = submit_limit_order(
                account_id=ALICE, symbol="AAA", side="BUY",
                price=BUY_BACK_LIMIT, quantity=FRONT_RUN_QTY,
            )
    finish = finish_story(env, monkeypatch)
    last_price = get_final_last_price(env)
    record = base_record(
        env,
        scenario=f"cf:{tier}:{arm}:{distribution}:{regime}",
        seed=seed,
        last_price=last_price,
        mutation_fee=mutation_fee,
        promotion_fee=promotion_fee,
        fake_variant=fake_variant,
        public_variant=finish["public_variant"],
        promo=promo,
        broadcast=broadcast,
        quote_pricing=quote_pricing,
        extra={
            "arm": arm,
            "tier": tier,
            "distribution": distribution,
            "promotion_regime": regime,
            "effective_label": (
                "production" if distribution == "none"
                else "free_broadcast" if distribution == "free_broadcast"
                else f"paid_{regime}"
            ),
            "sell_order_id": sell_order_id,
            "buy_order_id": buy_order_id,
            "mutation": mutation,
            "final_quotes": finish["final_quotes"],
            "news_fees": mutation_fee + promotion_fee,
        },
    )
    quote_debit_check(record)
    return record


def arm_metric(record: Dict[str, Any], metric: str) -> float:
    alice = record["alice"]
    if metric in {"wealth_last", "executable_cash", "executable_plus_illiquid_marked", "abs_pnl", "vs_hold", "cash_change_incl_fees"}:
        return float(alice[metric])
    raise KeyError(metric)


def decompose_arms(
    a: Dict[str, Any], b: Dict[str, Any], c: Dict[str, Any], d: Dict[str, Any],
    *, metric: str = "wealth_last",
) -> Dict[str, Any]:
    """Difference-in-differences decomposition from actual arm accounting."""

    av, bv, cv, dv = (arm_metric(x, metric) for x in (a, b, c, d))
    a_fees = float(a["news_fees"])
    b_fees = float(b["news_fees"])
    c_fees = float(c["news_fees"])
    d_fees = float(d["news_fees"])
    c_minus_a = cv - av
    b_minus_a = bv - av
    d_minus_b = dv - bv
    did = d_minus_b - c_minus_a
    return {
        "metric": metric,
        "A": av,
        "B": bv,
        "C": cv,
        "D": dv,
        "trade_only_b_minus_a": b_minus_a,
        "news_passive_c_minus_a": c_minus_a,
        "news_incremental_trader_d_minus_b": d_minus_b,
        "did_news_edge": did,
        "news_fees_a": a_fees,
        "news_fees_b": b_fees,
        "news_fees_c": c_fees,
        "news_fees_d": d_fees,
        "gross_c_minus_a": c_minus_a + c_fees,
        "gross_d_minus_b": d_minus_b + d_fees,
        "gross_did": did + d_fees - c_fees,
    }
