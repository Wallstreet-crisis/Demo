"""M1 timed bot reactions: real room clock, queue, ledger and matching.

Every test explicitly pins ``IF_NEWS_TIMING_MODE=timed`` and asserts the
active mode.  The low-level legacy immediate methods remain available for old
unit tests; the production timed path below runs through the real
``news_time`` queue, real deliveries/mutations, and real matching orders.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional
from uuid import uuid4

import pytest

from market_reaction_support import (
    cohort,
    count,
    deliver,
    in_room,
    latest_trace,
    make_account,
    make_engine,
    make_runner,
    orders_for,
    package,
    prepare_room,
    query,
    run_tick,
    setup_market,
    t,
    trades_for,
    variant_for_card,
)
from news_time_legacy import assert_timing_mode, pin_timed
from world_template_support import EPOCH, WorldEnv, iso, world_env  # noqa: F401

from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.market import get_last_price
from ifrontier.infra.sqlite.news import list_inbox
from ifrontier.services import news_time
from ifrontier.services.commonbot_emergency import (
    CommonBotCohortConfig,
    CommonBotEmergencyRunner,
)
from ifrontier.services.matching import submit_limit_order
from ifrontier.services.news import NewsService
from ifrontier.services.news_mutation import NewsMutationService

from market_reaction_support import card as make_card


ROOT_TEXT = "主干未断，支线抢修中。"
CHILD_TEXT = "主干断，支线抢修中。"
NEG_TEXT = "主干线路已断，支线停运，恢复时间未定。"
POS_TEXT = "主干线路正常，支线运行稳定，恢复时间待定。"
ALICE = "user:alice"
BUYER = "user:buyer"
SELLER = "user:seller"
BOT_A = "bot:ret:1"
BOT_B = "bot:ret:2"
BOT_INST = "bot:inst:1"


@pytest.fixture(autouse=True)
def _timed_mode(monkeypatch: pytest.MonkeyPatch) -> Any:
    pin_timed(monkeypatch)
    assert_timing_mode("timed")
    calls: List[Dict[str, Any]] = []

    def _forbidden(**kwargs: Any):
        calls.append(dict(kwargs))
        raise AssertionError("LLM must not be called in timed bot tests")

    monkeypatch.setattr("ifrontier.services.commonbot._llm_decide_from_news", _forbidden)
    yield calls
    assert calls == []


def _cohorts() -> List[CommonBotCohortConfig]:
    ret_a = replace(
        cohort("ret_a", BOT_A, persona="retail", judgment_mode="follow"),
        bot_id="commonbot:ret_a",
        conflict_hold=True,
    )
    ret_b = replace(
        cohort("ret_b", BOT_B, persona="retail", judgment_mode="contrarian"),
        bot_id="commonbot:ret_b",
        conflict_hold=True,
    )
    inst = replace(
        cohort("inst_a", BOT_INST, persona="institution", judgment_mode="follow"),
        bot_id="commonbot:inst_a",
        conflict_hold=True,
    )
    return [ret_a, ret_b, inst]


def _prepare(
    world_env: WorldEnv,
    *,
    cards: List[Dict[str, Any]],
    label: str,
    extra_settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    room, card_map = prepare_room(
        world_env,
        package(cards),
        label=label,
        extra_settings=extra_settings,
    )
    setup_market(room)
    make_account(room, ALICE, cash=100_000.0, news_user=True)
    make_account(room, BUYER, cash=500_000.0)
    make_account(room, SELLER, cash=500_000.0, positions={"AAA": 2_000.0, "BBB": 2_000.0})
    for bot in (BOT_A, BOT_B, BOT_INST):
        make_account(
            room,
            bot,
            cash=100_000.0,
            positions={"AAA": 200.0},
            owner_type="bot",
            news_user=True,
        )
    _store, news, runner = make_runner(_cohorts())
    _store2, _news2, engine = make_engine(runner=runner)
    return {
        "room": room,
        "card_map": card_map,
        "news": news,
        "runner": runner,
        "engine": engine,
    }


def _tick(env: Dict[str, Any], at: datetime) -> Dict[str, Any]:
    return run_tick(env["engine"], env["room"], at)


def _root(env: Dict[str, Any], key: str = "notice") -> str:
    return variant_for_card(env["room"], env["card_map"][key])


def _deliver_schedule(
    env: Dict[str, Any],
    variant_id: str,
    account_id: str,
    *,
    at: datetime,
    from_actor_id: str = "system",
    reason: str = "INTELLIGENCE:test",
) -> tuple[Any, Optional[Dict[str, Any]]]:
    event = deliver(
        env["news"],
        env["room"],
        variant_id,
        account_id,
        from_actor_id=from_actor_id,
        reason=reason,
        at=at,
    )
    with in_room(env["room"]):
        task = news_time.schedule_delivery_reaction(
            env["runner"], delivery_event=event, now=at
        )
    return event, task


def _task_for_delivery(
    env: Dict[str, Any], variant_id: str, account_id: str
) -> Optional[Dict[str, Any]]:
    with in_room(env["room"]):
        return news_time.get_task_by_dedupe(f"reaction:bot:delivery:{variant_id}:{account_id}")


def _get_task(env: Dict[str, Any], task_id: str) -> Optional[Dict[str, Any]]:
    with in_room(env["room"]):
        return news_time.get_task(task_id)


def _list_tasks(env: Dict[str, Any], **kwargs: Any) -> List[Dict[str, Any]]:
    with in_room(env["room"]):
        return news_time.list_tasks(**kwargs)


def _due(task_or_iso: Any) -> datetime:
    raw = task_or_iso.get("due_at") if isinstance(task_or_iso, dict) else task_or_iso
    return datetime.fromisoformat(str(raw)).astimezone(timezone.utc)


def _make_child(
    env: Dict[str, Any],
    parent_variant_id: str,
    target_text: str,
    *,
    at: datetime,
    editor: str = ALICE,
) -> str:
    """Create a same-source child version through the real mutation service."""

    deliver(
        env["news"],
        env["room"],
        parent_variant_id,
        editor,
        from_actor_id="system",
        reason="INTELLIGENCE:editor-copy",
        at=at,
    )
    service = NewsMutationService(env["news"])
    with in_room(env["room"]):
        quote = service.quote_mutation(
            parent_variant_id=parent_variant_id,
            editor_id=editor,
            new_text=target_text,
            visible_claim=None,
            now=at,
        )
        outcome = service.commit_mutation(
            editor_id=editor,
            new_text=target_text,
            visible_claim=None,
            parent_variant_id=parent_variant_id,
            quote_id=quote["quote_id"],
            max_spend_cash=1_000.0,
            now=at,
        )
    return str(outcome.new_variant_id)


def _decision_events(room: str, account_id: str) -> List[Dict[str, Any]]:
    rows = query(
        room,
        "SELECT event_id, occurred_at, payload_json FROM events "
        "WHERE event_type IN ('ai.commonbot.decision', 'EventType.AI_COMMONBOT_DECISION') "
        "AND json_extract(payload_json, '$.bot_id') = ? ORDER BY rowid ASC",
        (f"commonbot:{account_id.split(':')[-1]}",),
    )
    return rows


def _all_decision_rows(room: str) -> List[Dict[str, Any]]:
    return query(
        room,
        "SELECT event_id, occurred_at, payload_json FROM events "
        "WHERE event_type IN ('ai.commonbot.decision', 'EventType.AI_COMMONBOT_DECISION') "
        "ORDER BY rowid ASC",
    )


def _decision_rows_for(env: Dict[str, Any], bot_agent_id: str) -> List[Dict[str, Any]]:
    return [
        row
        for row in _all_decision_rows(env["room"])
        if str(json.loads(row.get("payload_json") or "{}").get("bot_id") or "") == bot_agent_id
    ]


def _material_variant_ids(trace: Optional[Dict[str, Any]]) -> List[str]:
    if not trace:
        return []
    out: List[str] = []
    for material in trace.get("materials") or []:
        if material.get("type") == "reader_context":
            for group in material.get("groups") or []:
                for item in group.get("materials") or []:
                    vid = str(item.get("variant_id") or "")
                    if vid:
                        out.append(vid)
    return out


def _setup_single_card(
    world_env: WorldEnv,
    monkeypatch: pytest.MonkeyPatch,
    *,
    label: str,
    text: str = ROOT_TEXT,
    extra_settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    card = make_card("notice", text=text, schedule_offset=10)
    env = _prepare(world_env, cards=[card], label=label, extra_settings=extra_settings)
    _tick(env, t(10))
    return env


def test_refutation_before_decision_is_seen_in_one_decision(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_single_card(world_env, monkeypatch, label="before")
    root_variant = _root(env)
    child = _make_child(env, root_variant, CHILD_TEXT, at=t(20))
    # V0 child arrives first, then the same-source positive root arrives BEFORE
    # either reaction is due.
    _, child_task = _deliver_schedule(env, child, BOT_A, at=t(21))
    _, root_task = _deliver_schedule(env, root_variant, BOT_A, at=t(22))
    child_due, root_due = _due(child_task), _due(root_task)
    first_due, second_due = min(child_due, root_due), max(child_due, root_due)
    assert first_due > t(22)
    _tick(env, first_due)
    decisions = _all_decision_rows(env["room"])
    # Exactly one decision, and it already used both same-source versions.
    assert len(decisions) == 1
    trace = latest_trace(env["room"], account_id=BOT_A, role="trader")
    assert trace is not None
    visible_ids = _material_variant_ids(trace)
    assert {child, root_variant}.issubset(set(visible_ids))
    context = next(m for m in trace["materials"] if m.get("type") == "reader_context")
    assert len(context["groups"]) >= 1
    group_ids = {m["variant_id"] for g in context["groups"] for m in g["materials"]}
    assert {child, root_variant}.issubset(group_ids)
    decision = trace["judgment"]["decisions"][0]
    assert decision["action"] == "HOLD"
    assert decision["strategy_signal"]["conflict"] >= 0.5
    assert trace["extra"]["scheduled_reaction"]["material_fingerprint"]
    assert orders_for(env["room"], BOT_A) == []
    # The other version's later-due task sees the material already decided.
    _tick(env, second_due)
    assert len(_decision_rows_for(env, "commonbot:ret_a")) == 1
    assert orders_for(env["room"], BOT_A) == []
    second_scheduled = root_task if root_due >= child_due else child_task
    second_task = _get_task(env, second_scheduled["task_id"])
    if second_task is None:
        print("DEBUG_TASKS=", json.dumps(_list_tasks(env), ensure_ascii=False, default=str))
    assert second_task is not None
    assert second_task["status"] == "DONE"
    assert second_task["result"].get("outcome") in {
        "SKIPPED_DUPLICATE_VERSION",
        "SKIPPED_MATERIAL_UNCHANGED",
    }


def test_refutation_same_tick_participates_and_later_task_skips(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_single_card(world_env, monkeypatch, label="same-tick")
    root_variant = _root(env)
    child = _make_child(env, root_variant, CHILD_TEXT, at=t(20))
    _, child_task = _deliver_schedule(env, child, BOT_A, at=t(21))
    child_due = _due(child_task)
    # Counter arrives exactly at V0's judgment instant, committed before the
    # reaction handler runs at now == child_due.
    _, root_task = _deliver_schedule(env, root_variant, BOT_A, at=child_due)
    assert _due(root_task) > child_due
    _tick(env, child_due)
    assert len(_decision_rows_for(env, "commonbot:ret_a")) == 1
    trace = latest_trace(env["room"], account_id=BOT_A, role="trader")
    assert trace is not None
    assert {child, root_variant}.issubset(set(_material_variant_ids(trace)))
    assert trace["judgment"]["decisions"][0]["action"] == "HOLD"
    assert orders_for(env["room"], BOT_A) == []
    _tick(env, _due(root_task))
    assert len(_decision_rows_for(env, "commonbot:ret_a")) == 1


def test_refutation_after_decision_cancels_resting_order(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_single_card(world_env, monkeypatch, label="after-rest")
    root_variant = _root(env)
    child = _make_child(env, root_variant, CHILD_TEXT, at=t(20))
    _, child_task = _deliver_schedule(env, child, BOT_A, at=t(21))
    _tick(env, _due(child_task))
    orders = orders_for(env["room"], BOT_A)
    assert orders and orders[0]["status"] == "OPEN"
    resting_id = orders[0]["order_id"]
    assert orders[0]["side"] == "SELL"
    assert trades_for(env["room"], "AAA") == []
    # The same-source positive root arrives after V0's resting order exists.
    _, root_task = _deliver_schedule(env, root_variant, BOT_A, at=_due(child_task) + timedelta(seconds=1))
    _tick(env, _due(root_task))
    after = orders_for(env["room"], BOT_A)
    cancelled = [o for o in after if o["order_id"] == resting_id]
    assert cancelled and cancelled[0]["status"] == "CANCELLED"
    assert trades_for(env["room"], "AAA") == []
    trace = latest_trace(env["room"], account_id=BOT_A, role="trader", variant_id=root_variant)
    assert trace is not None
    assert {child, root_variant}.issubset(set(_material_variant_ids(trace)))
    assert trace["judgment"]["decisions"][0]["action"] == "HOLD"
    assert trace["extra"]["scheduled_reaction"]["cancelled_orders"][0]["order_id"] == resting_id
    result = _task_for_delivery(env, root_variant, BOT_A)["result"]
    assert result["outcome"] == "HOLD"
    assert [o["order_id"] for o in result["cancelled_orders"]] == [resting_id]
    # A replay of the same completed task never submits again.
    with in_room(env["room"]):
        replay = env["runner"].process_scheduled_reaction(
            task=_task_for_delivery(env, root_variant, BOT_A), now=_due(root_task)
        )
    assert replay["outcome"] in {"SKIPPED_DUPLICATE_VERSION", "SKIPPED_MATERIAL_UNCHANGED"}
    assert len(orders_for(env["room"], BOT_A)) == len(after)


def test_refutation_after_fill_does_not_roll_back_trade(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_single_card(world_env, monkeypatch, label="after-fill")
    root_variant = _root(env)
    child = _make_child(env, root_variant, CHILD_TEXT, at=t(20))
    # A real resting bid lets the negative V0 bot order fill at T0+delay.
    with in_room(env["room"]):
        submit_limit_order(
            account_id=BUYER, symbol="AAA", side="BUY", price=9.99, quantity=500.0
        )
    _, child_task = _deliver_schedule(env, child, BOT_A, at=t(21))
    _tick(env, _due(child_task))
    orders_before = orders_for(env["room"], BOT_A)
    trades_before = trades_for(env["room"], "AAA")
    assert orders_before and orders_before[0]["status"] == "FILLED"
    assert trades_before, "V0 must fill against the real resting bid, not a fake trade"
    position_before = query(
        env["room"],
        "SELECT quantity FROM positions WHERE account_id = ? AND symbol = 'AAA'",
        (BOT_A.lower(),),
    )[0]["quantity"]
    # Counter arrives after the fill: the trade stays; only a normal new
    # decision may run.
    _, root_task = _deliver_schedule(
        env, root_variant, BOT_A, at=_due(child_task) + timedelta(seconds=1)
    )
    _tick(env, _due(root_task))
    assert trades_for(env["room"], "AAA") == trades_before
    position_after = query(
        env["room"],
        "SELECT quantity FROM positions WHERE account_id = ? AND symbol = 'AAA'",
        (BOT_A.lower(),),
    )[0]["quantity"]
    assert float(position_after) == pytest.approx(float(position_before), abs=1e-9)
    trace = latest_trace(env["room"], account_id=BOT_A, role="trader", variant_id=root_variant)
    assert trace is not None
    assert {child, root_variant}.issubset(set(_material_variant_ids(trace)))
    assert trace["judgment"]["decisions"][0]["action"] == "HOLD"
    result = _task_for_delivery(env, root_variant, BOT_A)["result"]
    assert result["outcome"] == "HOLD"
    assert result["cancelled_orders"] == []
    # The earlier FILLED order is untouched and remains the only trade.
    assert any(o["order_id"] == orders_before[0]["order_id"] and o["status"] == "FILLED" for o in orders_for(env["room"], BOT_A))


def test_private_delivery_is_isolated_per_cohort_and_counter_only_affects_receiver(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_single_card(world_env, monkeypatch, label="isolation")
    root_variant = _root(env)
    child = _make_child(env, root_variant, CHILD_TEXT, at=t(20))
    # A receives only the negative child; B receives only the positive root.
    _, a_task = _deliver_schedule(env, child, BOT_A, at=t(21))
    _, b_task = _deliver_schedule(env, root_variant, BOT_B, at=t(21))
    _tick(env, min(_due(a_task), _due(b_task)))
    _tick(env, max(_due(a_task), _due(b_task)))
    trace_a = latest_trace(env["room"], account_id=BOT_A, role="trader", variant_id=child)
    trace_b = latest_trace(env["room"], account_id=BOT_B, role="trader", variant_id=root_variant)
    assert trace_a is not None and trace_b is not None
    assert _material_variant_ids(trace_a) == [child]
    assert _material_variant_ids(trace_b) == [root_variant]
    # A follows its negative child -> SELL.  B is a contrarian reading only the
    # positive root -> SELL too; if A's private child had leaked into B's
    # context, the contradiction would have made B HOLD instead.
    assert trace_a["judgment"]["decisions"][0]["action"] == "SELL"
    assert trace_b["judgment"]["decisions"][0]["action"] == "SELL"
    assert trace_b["judgment"]["decisions"][0]["judgment_mode"] == "contrarian"
    a_orders = orders_for(env["room"], BOT_A)
    b_orders = orders_for(env["room"], BOT_B)
    assert a_orders and all(o["side"] == "SELL" for o in a_orders)
    assert b_orders and all(o["side"] == "SELL" for o in b_orders)
    assert trades_for(env["room"], "AAA") == []
    # B's private root was never in A's decision context, and vice versa.
    assert root_variant not in _material_variant_ids(trace_a)
    assert child not in _material_variant_ids(trace_b)
    # Later both receive the missing same-source counter; each conflict is
    # evaluated only from its own actual inbox and cancels its own resting order.
    next_at = max(_due(a_task), _due(b_task)) + timedelta(seconds=1)
    _, a_counter = _deliver_schedule(env, root_variant, BOT_A, at=next_at)
    _, b_counter = _deliver_schedule(env, child, BOT_B, at=next_at)
    _tick(env, min(_due(a_counter), _due(b_counter)))
    _tick(env, max(_due(a_counter), _due(b_counter)))
    for account, variant, cross in (
        (BOT_A, root_variant, child),
        (BOT_B, child, root_variant),
    ):
        trace = latest_trace(env["room"], account_id=account, role="trader", variant_id=variant)
        assert trace is not None
        ids = set(_material_variant_ids(trace))
        assert {variant, cross}.issubset(ids)
        assert trace["judgment"]["decisions"][0]["action"] == "HOLD"
        live = [o for o in orders_for(env["room"], account) if o["status"] != "CANCELLED"]
        assert live == []


def test_repeated_same_version_via_multiple_channels_and_replay_does_not_duplicate(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_single_card(world_env, monkeypatch, label="dedupe")
    root_variant = _root(env)
    child = _make_child(env, root_variant, CHILD_TEXT, at=t(20))
    _, task1 = _deliver_schedule(env, child, BOT_A, at=t(21))
    due1 = _due(task1)
    _tick(env, due1)
    orders_after = orders_for(env["room"], BOT_A)
    assert len(orders_after) == 1
    # A second delivery of the exact same version reuses the same task key.
    _, task2 = _deliver_schedule(
        env, child, BOT_A, at=due1 + timedelta(seconds=1), reason="PAID_PROMOTION"
    )
    assert task2 is not None and task2["task_id"] == task1["task_id"]
    assert len(_list_tasks(env, kind="NEWS_REACTION_BOT_DELIVERY")) == 1
    # A real broadcast exposure of the same version is a different channel but
    # must not cause a second emergency decision for this already-covered version.
    with in_room(env["room"]):
        broadcast_count, broadcast_event = env["news"].broadcast_variant(
            variant_id=child,
            channel="GLOBAL",
            visibility_level="NORMAL",
            actor_id=ALICE,
            correlation_id=uuid4(),
            now=due1 + timedelta(seconds=2),
        )
    assert broadcast_count >= 3 and broadcast_event is not None
    with in_room(env["room"]):
        broadcast_tasks = news_time.schedule_broadcast_reactions(
            env["runner"],
            broadcast_event=broadcast_event,
            now=due1 + timedelta(seconds=2),
            force=True,
        )
    bot_task = next(tk for tk in broadcast_tasks if tk.get("cohort_id") == "ret_a")
    _tick(env, _due(bot_task))
    skipped = _get_task(env, bot_task["task_id"])
    assert skipped["status"] == "DONE"
    assert skipped["result"]["outcome"] == "SKIPPED_DUPLICATE_VERSION"
    assert len(orders_for(env["room"], BOT_A)) == 1
    assert len(_decision_rows_for(env, "commonbot:ret_a")) == 1
    # Replaying the completed delivery task directly is also a no-op.
    with in_room(env["room"]):
        replay = env["runner"].process_scheduled_reaction(task=task1, now=due1 + timedelta(seconds=5))
    assert replay["outcome"] == "SKIPPED_DUPLICATE_VERSION"
    assert len(orders_for(env["room"], BOT_A)) == 1


def test_closed_market_open_backlog_defers_independently_then_reacts(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 600s game days: day 0 trades, day 1 is a holiday (600..1200), day 2 trades.
    extra = {
        "seconds_per_game_day": 600,
        "holiday_every_days": 1,
        "holiday_length_days": 1,
    }
    cards = [
        make_card("first", text=NEG_TEXT, schedule_offset=10),
        make_card("second", text=NEG_TEXT, schedule_offset=10),
    ]
    env = _prepare(world_env, cards=cards, label="open-backlog", extra_settings=extra)
    _tick(env, t(10))
    first_variant = _root(env, "first")
    second_variant = _root(env, "second")
    holiday = t(610)
    assert news_time.is_timed_mode() is True
    _, first_task = _deliver_schedule(env, first_variant, BOT_A, at=holiday)
    _, second_task = _deliver_schedule(env, second_variant, BOT_A, at=holiday + timedelta(seconds=2))
    first_due, second_due = _due(first_task), _due(second_task)
    assert first_due < t(1200) and second_due < t(1200)
    _tick(env, first_due)
    _tick(env, second_due)
    # Both tasks independently deferred to the same next open; neither dropped
    # or overwritten the other, and no orders were fabricated while closed.
    for task in (first_task, second_task):
        row = _get_task(env, task["task_id"])
        assert row["status"] == "PENDING"
        assert _due(row) == t(1200)
        assert row["result"].get("outcome") == "DEFERRED_MARKET_CLOSED"
    assert orders_for(env["room"], BOT_A) == []
    assert trades_for(env["room"], "AAA") == []
    _tick(env, t(1200))
    for task in (first_task, second_task):
        row = _get_task(env, task["task_id"])
        assert row["status"] == "DONE"
        assert row["result"]["status"] == "DONE"
    decision_rows = _all_decision_rows(env["room"])
    assert len(decision_rows) == 2
    trace_open = latest_trace(env["room"], account_id=BOT_A, role="trader")
    assert trace_open is not None
    # Each different source_group task runs on its own due trigger; old
    # delivery-time material may be outside the change lookback, but the
    # pending trigger itself is always visible (stale-marked if old).
    visible_ids = set(_material_variant_ids(trace_open))
    assert visible_ids and visible_ids.issubset({first_variant, second_variant})
    outcomes = [
        _get_task(env, task["task_id"])["result"]["outcome"]
        for task in (first_task, second_task)
    ]
    assert all(o in {"ORDERED", "FILLED", "HOLD"} for o in outcomes)
    live_orders = [o for o in orders_for(env["room"], BOT_A) if o["status"] != "CANCELLED"]
    assert len(live_orders) >= 1
    traces = query(
        env["room"],
        "SELECT trace_id, trigger_type, variant_id FROM market_reaction_traces "
        "WHERE account_id = ? AND trigger_type = 'delivery' ORDER BY rowid ASC",
        (BOT_A,),
    )
    assert len(traces) == 2


def test_cohort_delays_ordinary_vs_slow_institution_and_deterministic(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_single_card(world_env, monkeypatch, label="cohort-delays", text=NEG_TEXT)
    root = _root(env)
    ev_a, task_a = _deliver_schedule(env, root, BOT_A, at=t(21))
    ev_i, task_i = _deliver_schedule(env, root, BOT_INST, at=t(21))
    assert task_a is not None and task_i is not None
    payload_a = task_a["payload"]
    payload_i = task_i["payload"]
    delay_a = float(payload_a["delay_seconds"])
    delay_i = float(payload_i["delay_seconds"])
    # Ordinary retail cohort: 12-24s; slower institution cohort: 28-55s.
    assert 12.0 <= delay_a <= 24.0 and payload_a["slow"] is False
    assert 28.0 <= delay_i <= 55.0 and payload_i["slow"] is True
    assert payload_a["timing_mode"] == "timed" and payload_i["timing_mode"] == "timed"
    assert _due(task_a) == t(21) + timedelta(seconds=delay_a)
    assert _due(task_i) == t(21) + timedelta(seconds=delay_i)
    # Scheduling the same delivery again (retry/restart) derives the same
    # seed/delay and the same existing task row: no resampling.
    with in_room(env["room"]):
        again_a = env["runner"].schedule_delivery_reaction(delivery_event=ev_a, now=t(21))
        again_i = env["runner"].schedule_delivery_reaction(delivery_event=ev_i, now=t(21))
    assert again_a["payload"]["delay_seconds"] == delay_a
    assert again_i["payload"]["delay_seconds"] == delay_i
    assert again_a["payload"]["schedule_seed"] == payload_a["schedule_seed"]
    assert again_i["payload"]["schedule_seed"] == payload_i["schedule_seed"]
    assert again_a["dedupe_key"] == task_a["dedupe_key"] == f"reaction:bot:delivery:{root}:{BOT_A}"
    assert again_i["dedupe_key"] == task_i["dedupe_key"] == f"reaction:bot:delivery:{root}:{BOT_INST}"

    # At the ordinary due instant only the retail cohort has acted; the slow
    # institution still has no order until its own due instant.
    _tick(env, _due(task_a))
    assert orders_for(env["room"], BOT_A)
    assert orders_for(env["room"], BOT_INST) == []
    _tick(env, _due(task_i))
    inst_trace = latest_trace(env["room"], account_id=BOT_INST, role="trader", variant_id=root)
    assert inst_trace is not None
    assert inst_trace["judgment"]["decisions"][0]["action"] == "SELL"
    assert orders_for(env["room"], BOT_INST)
    row_a = _get_task(env, task_a["task_id"])
    row_i = _get_task(env, task_i["task_id"])
    assert row_a["status"] == "DONE" and row_i["status"] == "DONE"


def test_broadcast_attention_miss_is_recorded_without_marking_version_read(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_single_card(world_env, monkeypatch, label="attention-miss", text=NEG_TEXT)
    root = _root(env)
    with in_room(env["room"]):
        broadcast_event = env["news"].broadcast_variant(
            variant_id=root,
            channel="GLOBAL_MANDATORY",
            visibility_level="NORMAL",
            actor_id="system",
            correlation_id=uuid4(),
            now=t(10),
        )[1]
    monkeypatch.setattr(
        "ifrontier.services.commonbot_scheduled.attention_draw",
        lambda **kwargs: {
            "attention": False,
            "roll": 1.0,
            "probability": 0.4,
            "reason": "attention_miss_test",
        },
    )
    with in_room(env["room"]):
        tasks = news_time.schedule_broadcast_reactions(
            env["runner"], broadcast_event=broadcast_event, now=t(10)
        )
    task_a = next(t for t in tasks if t["cohort_id"] == "ret_a")
    payload = task_a["payload"]
    assert payload["attention"] is False
    assert float(payload["delay_seconds"]) == 0.0
    assert _due(task_a) == t(10)
    _tick(env, t(10))
    row = _get_task(env, task_a["task_id"])
    assert row["status"] == "DONE"
    assert row["result"]["outcome"] == "SKIPPED_ATTENTION"
    assert orders_for(env["room"], BOT_A) == []
    assert latest_trace(env["room"], account_id=BOT_A, role="trader") is None

    # The version was not marked read/covered by the attention miss: a later
    # real direct delivery still produces the first emergency decision.
    _ev, direct_task = _deliver_schedule(env, root, BOT_A, at=t(20))
    assert direct_task is not None
    _tick(env, _due(direct_task))
    trace = latest_trace(env["room"], account_id=BOT_A, role="trader", variant_id=root)
    assert trace is not None
    assert trace["judgment"]["decisions"][0]["action"] == "SELL"
    assert orders_for(env["room"], BOT_A)


def test_legacy_immediate_pending_slots_are_independent(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Low-level immediate API keeps multi-slot pending for old callers.

    This is a compatibility test of the direct API, still under explicit timed
    mode for the room/queue assertions elsewhere; the production timed path is
    covered by the closed-market test above.
    """

    extra = {
        "seconds_per_game_day": 600,
        "holiday_every_days": 1,
        "holiday_length_days": 1,
    }
    cards = [
        make_card("first", text=NEG_TEXT, schedule_offset=10),
        make_card("second", text=NEG_TEXT, schedule_offset=10),
    ]
    env = _prepare(world_env, cards=cards, label="legacy-slots", extra_settings=extra)
    _tick(env, t(10))
    holiday = t(610)
    monkeypatch.setenv("IF_GAME_NOW_UTC", iso(holiday))
    with in_room(env["room"]):
        for variant in (_root(env, "first"), _root(env, "second")):
            ev = env["news"].broadcast_variant(
                variant_id=variant,
                channel="GLOBAL_MANDATORY",
                visibility_level="NORMAL",
                actor_id="system",
                correlation_id=uuid4(),
                now=holiday,
            )[1]
            env["runner"].maybe_react(broadcast_event=ev, force=True)
    # Both closed-market triggers are kept (no single-slot overwrite).
    assert len(env["runner"]._pending_market_open) == 2
    open_now = t(1210)
    monkeypatch.setenv("IF_GAME_NOW_UTC", iso(open_now))
    with in_room(env["room"]):
        emitted = env["runner"].maybe_react_on_market_open()
    assert emitted
    assert len(_all_decision_rows(env["room"])) >= 2
    assert env["runner"]._pending_market_open == []
