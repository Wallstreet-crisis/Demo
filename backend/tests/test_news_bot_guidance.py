"""M1 timed system guidance for bots and market-maker guidance delays.

Every test explicitly pins ``IF_NEWS_TIMING_MODE=timed``.  Guidance remains
bound to the exact runtime version + actual recipient + validity window +
once-only/rounds consumption; MM guidance becomes actionable only after real
receipt + 8-15 room seconds and is applied at a real quote round.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pytest

from market_reaction_support import (
    card as make_card,
    cohort,
    count,
    deliver,
    guidance_remaining,
    in_room,
    latest_trace,
    list_issuances,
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
from world_template_support import WorldEnv, iso, world_env  # noqa: F401

from ifrontier.services import market_maker as market_maker_module
from ifrontier.services import news_time, system_guidance
from ifrontier.services.commonbot_emergency import CommonBotCohortConfig
from ifrontier.services.market_maker import MarketMaker, MarketMakerConfig
from ifrontier.services.matching import submit_limit_order
from ifrontier.services.news_mutation import NewsMutationService


ALICE = "user:alice"
BOT_A = "bot:ret:1"
BOT_B = "bot:ret:2"
MM = "mm:test"
ROOT_TEXT = "主干未断，支线抢修中。"
CHILD_TEXT = "主干断，支线抢修中。"
NEG_TEXT = "主干线路已断，支线停运，恢复时间未定。"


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
    return [
        replace(
            cohort("ret_a", BOT_A, persona="retail", judgment_mode="follow"),
            bot_id="commonbot:ret_a",
            conflict_hold=True,
        ),
        replace(
            cohort("ret_b", BOT_B, persona="retail", judgment_mode="contrarian"),
            bot_id="commonbot:ret_b",
            conflict_hold=True,
        ),
    ]


def _prepare(
    world_env: WorldEnv,
    *,
    cards: List[Dict[str, Any]],
    label: str,
) -> Dict[str, Any]:
    room, card_map = prepare_room(world_env, package(cards), label=label)
    setup_market(room)
    make_account(room, ALICE, cash=100_000.0, news_user=True)
    make_account(room, "user:buyer", cash=500_000.0)
    for bot in (BOT_A, BOT_B):
        make_account(
            room,
            bot,
            cash=100_000.0,
            positions={"AAA": 200.0, "BBB": 20.0},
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


def _make_child(env: Dict[str, Any], parent: str, target: str, *, at: datetime) -> str:
    deliver(
        env["news"], env["room"], parent, ALICE,
        from_actor_id="system", reason="INTELLIGENCE:editor-copy", at=at,
    )
    svc = NewsMutationService(env["news"])
    with in_room(env["room"]):
        q = svc.quote_mutation(
            parent_variant_id=parent, editor_id=ALICE, new_text=target,
            visible_claim=None, now=at,
        )
        out = svc.commit_mutation(
            editor_id=ALICE, new_text=target, parent_variant_id=parent,
            quote_id=q["quote_id"], max_spend_cash=1_000.0, now=at,
        )
    return str(out.new_variant_id)


def _schedule_delivery(
    env: Dict[str, Any], variant: str, account: str, *, at: datetime, reason: str = "INTELLIGENCE:test"
) -> Dict[str, Any]:
    event = deliver(
        env["news"], env["room"], variant, account,
        from_actor_id="system", reason=reason, at=at,
    )
    with in_room(env["room"]):
        task = news_time.schedule_delivery_reaction(
            env["runner"], delivery_event=event, now=at
        )
    assert task is not None
    return task


def _due(task: Dict[str, Any]) -> datetime:
    return datetime.fromisoformat(str(task["due_at"])).astimezone(timezone.utc)


def _task(env: Dict[str, Any], variant: str, account: str) -> Optional[Dict[str, Any]]:
    with in_room(env["room"]):
        return news_time.get_task_by_dedupe(f"reaction:bot:delivery:{variant}:{account}")


def _trace(env: Dict[str, Any], account: str, variant: str) -> Optional[Dict[str, Any]]:
    return latest_trace(env["room"], account_id=account, role="trader", variant_id=variant)


def _mm_setup(world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch, *, label: str, ttl: int = 120) -> Dict[str, Any]:
    monkeypatch.setattr(market_maker_module, "BASELINE_CAPITAL", 1_000_000.0)
    guidance = {
        "id": "mm-delay-guidance",
        "targets": [
            {
                "role": "market_maker",
                "audience": "private",
                "decision": "widen_spread",
                "symbols": ["AAA"],
                "spread_multiplier": 4.0,
                "size_multiplier": 0.25,
                "rounds": 1,
                "ttl_seconds": ttl,
                "note": "做市商真实收件后延迟应用，仅一轮",
            }
        ],
    }
    card = make_card("notice", text=NEG_TEXT, symbols=["AAA"], guidance=guidance, schedule_offset=10)
    env = _prepare(world_env, cards=[card], label=label)
    make_account(
        env["room"],
        MM,
        cash=1_000_000.0,
        positions={"AAA": 300.0, "BBB": 300.0},
        owner_type="market_maker",
        news_user=True,
    )
    _tick(env, t(10))
    root = variant_for_card(env["room"], env["card_map"]["notice"])
    return {**env, "root": root}


def _mm(account: str = MM) -> MarketMaker:
    return MarketMaker(cfg=MarketMakerConfig(account_id=account, spread_pct=0.02, min_qty=1.0))


def test_mm_guidance_waits_for_receipt_plus_8_to_15s_once_and_restart_is_stable(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _mm_setup(world_env, monkeypatch, label="mm-delay", ttl=120)
    root = env["root"]
    with in_room(env["room"]):
        issuance = list_issuances(env["room"], variant_id=root)[0]
    obs = t(10)
    monkeypatch.setenv("IF_GAME_NOW_UTC", iso(obs))
    # Delivered privately to the MM at t(10): real receipt observation.
    deliver(
        env["news"], env["room"], root, MM,
        from_actor_id="system", reason="INTELLIGENCE:mm-tip", at=obs,
    )
    with in_room(env["room"]):
        delay = system_guidance.mm_guidance_delay_seconds(
            issuance["issuance_id"], MM, variant_id=root
        )
    assert 8.0 <= delay <= 15.0
    effective = obs + timedelta(seconds=delay)

    # One second before the receipt+delay instant: not applicable, not consumed.
    paused_now = effective - timedelta(seconds=1)
    monkeypatch.setenv("IF_GAME_NOW_UTC", iso(paused_now))
    mm1 = _mm()
    with in_room(env["room"]):
        mm1.tick_once(record_trace=True)
    trace1 = latest_trace(env["room"], account_id=MM, role="market_maker")
    assert trace1 is not None
    assert trace1["judgment"]["guidance_applied"] == []
    skipped1 = trace1["extra"]["guidance"]["skipped"]
    assert any(s.get("reason") == "GUIDANCE_NOT_YET_DUE" for s in skipped1)
    assert any(s.get("effective_at") == effective.isoformat() for s in skipped1)
    assert guidance_remaining(env["room"], issuance, MM) == 1

    # Simulated pause/restart: a fresh MarketMaker at the same frozen clock
    # derives the identical effective instant and still does not consume.
    mm2 = _mm()
    with in_room(env["room"]):
        resolved = mm2._resolve_mm_guidance(now=paused_now)
        mm2.tick_once(record_trace=True)
    assert resolved["available"] == []
    assert any(
        s.get("effective_at") == effective.isoformat()
        for s in resolved["skipped"]
        if s.get("reason") == "GUIDANCE_NOT_YET_DUE"
    )
    assert guidance_remaining(env["room"], issuance, MM) == 1

    # Resume at the actionable instant: applied once in a real quote round.
    monkeypatch.setenv("IF_GAME_NOW_UTC", iso(effective))
    with in_room(env["room"]):
        quotes_events = mm2.tick_once(record_trace=True)
    trace2 = latest_trace(env["room"], account_id=MM, role="market_maker")
    assert trace2 is not None
    applied = trace2["judgment"]["guidance_applied"]
    assert applied and applied[0]["decision"] == "widen_spread"
    assert applied[0]["observation_kind"] == "delivery"
    assert applied[0]["delay_seconds"] == pytest.approx(delay)
    assert applied[0]["actionable_at"] == effective.isoformat()
    assert guidance_remaining(env["room"], issuance, MM) == 0
    quotes = {q["symbol"]: q for q in trace2["judgment"]["quotes"]}
    assert quotes["AAA"]["effective_spread"] > quotes["AAA"]["base_spread"]
    assert quotes["AAA"]["guidance_issuance_ids"] == [issuance["issuance_id"]]

    # Restart after consumption: a fresh instance cannot reuse the round.
    monkeypatch.setenv("IF_GAME_NOW_UTC", iso(effective + timedelta(seconds=1)))
    mm3 = _mm()
    with in_room(env["room"]):
        mm3.tick_once(record_trace=True)
    trace3 = latest_trace(env["room"], account_id=MM, role="market_maker")
    assert trace3 is not None
    assert trace3["judgment"]["guidance_applied"] == []
    assert any(
        s.get("reason") == "ROUNDS_EXHAUSTED"
        for s in trace3["extra"]["guidance"]["skipped"]
    )
    assert guidance_remaining(env["room"], issuance, MM) == 0
    with in_room(env["room"]):
        assert count(
            env["room"],
            "SELECT COUNT(*) FROM system_guidance_state WHERE issuance_id = ? AND account_id = ? AND rounds_used = 1",
            (issuance["issuance_id"], MM),
        ) == 1


def test_mm_guidance_expired_before_actionable_is_recorded_missed(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _mm_setup(world_env, monkeypatch, label="mm-expired", ttl=1)
    root = env["root"]
    with in_room(env["room"]):
        issuance = list_issuances(env["room"], variant_id=root)[0]
    obs = t(10)
    monkeypatch.setenv("IF_GAME_NOW_UTC", iso(obs))
    deliver(
        env["news"], env["room"], root, MM,
        from_actor_id="system", reason="INTELLIGENCE:mm-tip", at=obs,
    )
    # TTL=1s; receipt+8-15s is strictly after the guidance deadline.
    expired_now = t(12)
    monkeypatch.setenv("IF_GAME_NOW_UTC", iso(expired_now))
    mm = _mm()
    with in_room(env["room"]):
        mm.tick_once(record_trace=True)
    trace = latest_trace(env["room"], account_id=MM, role="market_maker")
    assert trace is not None
    assert trace["judgment"]["guidance_applied"] == []
    skipped = trace["extra"]["guidance"]["skipped"]
    expired = next(s for s in skipped if s.get("reason") == "GUIDANCE_EXPIRED")
    assert expired.get("missed") is True
    assert expired.get("missed_reason") == "GUIDANCE_EXPIRED"
    assert any(
        m.get("issuance_id") == issuance["issuance_id"]
        for m in trace["extra"]["guidance"]["missed"]
    )
    assert guidance_remaining(env["room"], issuance, MM) == 1
    quotes = {q["symbol"]: q for q in trace["judgment"]["quotes"]}
    assert quotes["AAA"]["effective_spread"] == pytest.approx(
        quotes["AAA"]["base_spread"], rel=1e-9
    )


def test_bot_guidance_exact_version_audience_receipt_once_and_missed(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    guidance = {
        "id": "retail-wrong-symbol",
        "targets": [
            {
                "role": "retail",
                "audience": "private",
                "cohort_id": "ret_a",
                "decision": "wrong_symbol",
                "target_symbol": "BBB",
                "size_multiplier": 1.5,
                "ttl_seconds": 600,
                "note": "仅 ret_a 收到准确版本后误买 BBB",
            }
        ],
    }
    card = make_card("notice", text=ROOT_TEXT, symbols=["AAA"], guidance=guidance, schedule_offset=10)
    env = _prepare(world_env, cards=[card], label="bot-guidance")
    _tick(env, t(10))
    root = variant_for_card(env["room"], env["card_map"]["notice"])
    with in_room(env["room"]):
        issuance = list_issuances(env["room"], variant_id=root)[0]
    # A player rewrite is a different exact version: it must not inherit the
    # root's privileged guidance.
    child = _make_child(env, root, CHILD_TEXT, at=t(20))

    # No bot decision/order before the scheduled receipt+delay instant.
    task_child = _schedule_delivery(env, child, BOT_A, at=t(21))
    assert t(21) < _due(task_child)
    assert orders_for(env["room"], BOT_A) == []
    assert latest_trace(env["room"], account_id=BOT_A, role="trader") is None
    _tick(env, _due(task_child))
    trace_child = _trace(env, BOT_A, child)
    assert trace_child is not None
    assert trace_child["guidance_id"] == ""
    assert trace_child["judgment"]["decisions"][0]["guidance_applied"] is False
    assert trace_child["judgment"]["decisions"][0]["symbol"] == "AAA"
    assert not any(m.get("type") == "system_guidance" for m in trace_child["materials"])
    assert guidance_remaining(env["room"], issuance, BOT_A) == 1

    # Exact root delivered privately to the target cohort A: guidance applies
    # once at the valid quote/order round, redirecting the reaction to BBB.
    task_root = _schedule_delivery(env, root, BOT_A, at=t(22))
    _tick(env, _due(task_root))
    trace_root = _trace(env, BOT_A, root)
    assert trace_root is not None
    decision = trace_root["judgment"]["decisions"][0]
    assert decision["guidance_applied"] is True
    assert decision["symbol"] == "BBB" and decision["signal_symbol"] == "AAA"
    assert trace_root["guidance_id"] == "retail-wrong-symbol"
    assert any(m.get("type") == "system_guidance" for m in trace_root["materials"])
    assert guidance_remaining(env["room"], issuance, BOT_A) == 0
    root_orders = orders_for(env["room"], BOT_A)
    # Child (negative) and root (positive) are both in A's actual inbox: the
    # guidance is applied once, but the visible same-source conflict cancels
    # the directional signal, so the guided wrong-symbol trade correctly holds.
    assert trace_root["judgment"]["decisions"][0]["action"] == "HOLD"
    assert not any(o["symbol"] == "BBB" and o["status"] != "CANCELLED" for o in root_orders)
    # The earlier ordinary AAA order was replaced through the real book.
    child_orders = [o for o in root_orders if o["symbol"] == "AAA"]
    assert all(o["status"] == "CANCELLED" for o in child_orders)

    # Repeated delivery of the same exact version reuses the task and cannot
    # consume/apply guidance or submit a second order.
    before_orders = orders_for(env["room"], BOT_A)
    deliv2 = deliver(
        env["news"], env["room"], root, BOT_A,
        from_actor_id="system", reason="PAID_PROMOTION", at=_due(task_root) + timedelta(seconds=1),
    )
    with in_room(env["room"]):
        task2 = news_time.schedule_delivery_reaction(
            env["runner"], delivery_event=deliv2, now=_due(task_root) + timedelta(seconds=1)
        )
    assert task2 is not None and task2["task_id"] == task_root["task_id"]
    with in_room(env["room"]):
        replay = env["runner"].process_scheduled_reaction(
            task=news_time.get_task(task_root["task_id"]),
            now=_due(task_root) + timedelta(seconds=2),
        )
    assert replay["outcome"] == "SKIPPED_DUPLICATE_VERSION"
    assert orders_for(env["room"], BOT_A) == before_orders
    assert guidance_remaining(env["room"], issuance, BOT_A) == 0

    # A non-target cohort receiving the same root gets the ordinary rule only;
    # it neither applies nor consumes the target-scoped guidance.
    task_b = _schedule_delivery(env, root, BOT_B, at=_due(task_root) + timedelta(seconds=3))
    _tick(env, _due(task_b))
    trace_b = _trace(env, BOT_B, root)
    assert trace_b is not None
    assert trace_b["guidance_id"] == ""
    assert trace_b["judgment"]["decisions"][0]["guidance_applied"] is False
    assert not any(m.get("type") == "system_guidance" for m in trace_b["materials"])
    assert guidance_remaining(env["room"], issuance, BOT_B) == 1
    assert all(o["symbol"] != "BBB" for o in orders_for(env["room"], BOT_B))


def test_bot_guidance_clean_receipt_applies_once_with_real_wrong_symbol_order(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    guidance = {
        "id": "retail-wrong-symbol-clean",
        "targets": [
            {
                "role": "retail",
                "audience": "private",
                "cohort_id": "ret_a",
                "decision": "wrong_symbol",
                "target_symbol": "BBB",
                "size_multiplier": 1.5,
                "ttl_seconds": 600,
                "note": "干净收件：准确版本 + 准确受众，引导一次真实误买",
            }
        ],
    }
    card = make_card("notice", text=NEG_TEXT, symbols=["AAA"], guidance=guidance, schedule_offset=10)
    env = _prepare(world_env, cards=[card], label="bot-guidance-clean")
    _tick(env, t(10))
    root = variant_for_card(env["room"], env["card_map"]["notice"])
    with in_room(env["room"]):
        issuance = list_issuances(env["room"], variant_id=root)[0]
    task = _schedule_delivery(env, root, BOT_A, at=t(21))
    assert orders_for(env["room"], BOT_A) == []
    assert latest_trace(env["room"], account_id=BOT_A, role="trader") is None
    _tick(env, _due(task))
    trace = _trace(env, BOT_A, root)
    assert trace is not None
    decision = trace["judgment"]["decisions"][0]
    assert decision["guidance_applied"] is True
    assert decision["symbol"] == "BBB" and decision["signal_symbol"] == "AAA"
    assert decision["action"] == "SELL"
    assert trace["guidance_id"] == "retail-wrong-symbol-clean"
    assert any(m.get("type") == "system_guidance" for m in trace["materials"])
    assert guidance_remaining(env["room"], issuance, BOT_A) == 0
    orders = orders_for(env["room"], BOT_A)
    assert orders and orders[0]["symbol"] == "BBB" and orders[0]["side"] == "SELL"
    assert orders[0]["status"] in {"OPEN", "PARTIAL_FILLED", "FILLED"}
    assert trace["orders"] and trace["orders"][0]["order_id"] == orders[0]["order_id"]
    assert trace["orders"][0]["symbol"] == "BBB"


def test_bot_guidance_expiry_is_missed_while_ordinary_rule_still_runs(
    world_env: WorldEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    guidance = {
        "id": "expired-wrong-symbol",
        "targets": [
            {
                "role": "retail",
                "audience": "private",
                "cohort_id": "ret_a",
                "decision": "wrong_symbol",
                "target_symbol": "BBB",
                "ttl_seconds": 1,
                "note": "引导在可行动前过期，只记错过",
            }
        ],
    }
    card = make_card("notice", text=NEG_TEXT, symbols=["AAA"], guidance=guidance, schedule_offset=10)
    env = _prepare(world_env, cards=[card], label="bot-guidance-expiry")
    _tick(env, t(10))
    root = variant_for_card(env["room"], env["card_map"]["notice"])
    with in_room(env["room"]):
        issuance = list_issuances(env["room"], variant_id=root)[0]
    task = _schedule_delivery(env, root, BOT_A, at=t(10))
    assert _due(task) > t(11)
    _tick(env, _due(task))
    trace = _trace(env, BOT_A, root)
    assert trace is not None
    assert trace["guidance_id"] == ""
    decision = trace["judgment"]["decisions"][0]
    assert decision["guidance_applied"] is False
    # Ordinary visible-text rule still runs (AAA, not the expired BBB target).
    assert decision["symbol"] == "AAA"
    assert decision["action"] == "SELL"
    assert not any(m.get("type") == "system_guidance" for m in trace["materials"])
    skipped = trace["extra"]["guidance"]["skipped"]
    assert any(
        s.get("reason") == "GUIDANCE_EXPIRED" and s.get("missed") is True
        for s in skipped
    )
    assert guidance_remaining(env["room"], issuance, BOT_A) == 1
    assert all(o["symbol"] != "BBB" for o in orders_for(env["room"], BOT_A))
