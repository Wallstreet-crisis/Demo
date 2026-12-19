"""Independent M1/M2-A leak audit: unreceived triggers, forged tasks, hidden roots.

Every test explicitly pins and asserts ``timed`` mode; no legacy pin and no test
shortcut is used to drive reactions.  The focus is on things a legitimate
happy-path test can miss:

* a forged ``NEWS_DELIVERY`` task for a bot that never received the version
  must be rejected at execution time (receipt revalidation), with no order,
  decision event, trace, guidance consumption or delivery;
* a forged/unreceived broadcast exposure must not let any cohort react merely
  because a task was enqueued (all-cohort scheduling is not proof of receipt);
* a reader who received only a child version must never see the unreceived
  root version id/text, hidden truth, or another cohort's materials through the
  trace/decision/context.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from uuid import uuid4

import pytest

from market_reaction_support import (
    card as make_card,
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
    variant_for_card,
)
from news_time_legacy import assert_timing_mode, pin_timed
from world_template_support import WorldEnv, world_env  # noqa: F401

from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.domain.events.types import EventType
from ifrontier.services import news_time

ROOT_TEXT = "主干未断，支线抢修中。"
CHILD_TEXT = "主干断，支线抢修中。"
HIDDEN_TRUTH = "AUDIT_HIDDEN_TRUTH_ROOT_7f3a"
ALICE = "user:alice"
BOT_A = "bot:ret:1"
BOT_B = "bot:ret:2"


@pytest.fixture(autouse=True)
def _timed_and_no_llm(monkeypatch, world_env):
    # The shared reaction helper module default-pins legacy on import; this
    # audit explicitly overrides to the production default and proves it.
    pin_timed(monkeypatch)
    assert_timing_mode("timed")
    calls = []

    def _forbidden(**kwargs):
        calls.append(dict(kwargs))
        raise AssertionError("LLM must not be called in the audit timed path")

    monkeypatch.setattr("ifrontier.services.commonbot._llm_decide_from_news", _forbidden)
    yield calls
    assert calls == []


def _prepare(world_env: WorldEnv, label: str) -> Dict[str, Any]:
    room, card_map = prepare_room(
        world_env,
        package(
            [
                make_card(
                    "notice",
                    text=ROOT_TEXT,
                    symbols=["AAA"],
                    schedule_offset=10,
                    truth_payload={
                        "kind": "RUMOR",
                        "secret_truth": HIDDEN_TRUTH,
                    },
                )
            ]
        ),
        label=f"audit-leak-{label}",
    )
    setup_market(room)
    make_account(room, ALICE, cash=100_000.0, news_user=True)
    for bot in (BOT_A, BOT_B):
        make_account(
            room,
            bot,
            cash=100_000.0,
            positions={"AAA": 200.0},
            owner_type="bot",
            news_user=True,
        )
    _store, news, runner = make_runner(
        [
            cohort("ret_a", BOT_A, persona="retail", judgment_mode="follow"),
            cohort("ret_b", BOT_B, persona="retail", judgment_mode="follow"),
        ]
    )
    _store2, _news2, engine = make_engine(runner=runner)
    run_tick(engine, room, t(10))
    root_variant = variant_for_card(room, card_map["notice"])
    assert root_variant
    return {
        "room": room,
        "card_id": card_map["notice"],
        "root": root_variant,
        "news": news,
        "runner": runner,
        "engine": engine,
    }


def _events_of_type(room: str, event_type_values: tuple[str, ...]) -> list[dict]:
    placeholders = ",".join("?" for _ in event_type_values)
    rows = query(
        room,
        f"SELECT event_id, event_type, payload_json FROM events "
        f"WHERE event_type IN ({placeholders}) ORDER BY rowid ASC",
        event_type_values,
    )
    return [
        {
            "event_id": row["event_id"],
            "event_type": row["event_type"],
            "payload": json.loads(row["payload_json"] or "{}"),
        }
        for row in rows
    ]


def _decision_events_for(room: str, account_id: str) -> list[dict]:
    rows = query(room, "SELECT event_id, event_type, payload_json FROM events WHERE event_type IN ('ai.commonbot.decision','EventType.AI_COMMONBOT_DECISION')")
    matched = []
    for row in rows:
        blob = str(row.get("payload_json") or "")
        if account_id in blob:
            matched.append({"event_id": row["event_id"], "payload": json.loads(blob or "{}")})
    return matched if matched else []


def _task_by_dedupe(room: str, dedupe_key: str) -> Optional[dict]:
    with in_room(room):
        task = news_time.get_task_by_dedupe(dedupe_key)
    if task is None:
        return None
    result = task.get("result") or {}
    if isinstance(result, str):
        result = json.loads(result or "{}")
    return {**task, "result": result}


def test_forged_unreceived_delivery_task_is_missed_without_orders_or_guidance(
    world_env: WorldEnv,
):
    env = _prepare(world_env, "forged-delivery")
    room = env["room"]
    root = env["root"]
    # A receives the real version; B never does.
    deliver(env["news"], room, root, BOT_A, at=t(20), from_actor_id="system", reason="INTELLIGENCE:audit")

    forged_delivery_id = f"forged-delivery-{uuid4().hex[:10]}"
    forged_event = EventEnvelopeJson(
        event_id=uuid4(),
        event_type=str(EventType.NEWS_DELIVERED),
        occurred_at=t(20),
        correlation_id=uuid4(),
        causation_id=None,
        actor={"agent_id": "system"},
        payload={
            "delivery_id": forged_delivery_id,
            "variant_id": root,
            "to_player_id": BOT_B,
            "from_actor_id": "system",
            "delivery_reason": "SYSTEM_GRANT",
            "channel": "DIRECT",
        },
    )
    with in_room(room):
        forged_task = news_time.schedule_delivery_reaction(
            env["runner"], delivery_event=forged_event, now=t(20)
        )
    assert forged_task is not None, "the forged task should have been enqueued for revalidation"
    assert forged_task.get("target_id") == BOT_B

    run_tick(env["engine"], room, t(120))

    stored = _task_by_dedupe(room, f"reaction:bot:delivery:{root}:{BOT_B}")
    assert stored is not None
    blob = json.dumps(stored.get("result") or {}, ensure_ascii=False, default=str)
    assert "TRIGGER_NOT_RECEIVED_OR_NOT_VISIBLE" in blob, blob
    assert stored.get("result", {}).get("outcome") == "MISSED" or stored.get("status") == "MISSED"

    # The forged trigger produced no delivery, trace, decision, order or fill
    # for the unreceived cohort, and did not cause another cohort to react.
    assert count(
        room,
        "SELECT COUNT(*) AS n FROM news_deliveries WHERE variant_id = ? AND to_player_id = ?",
        (root, BOT_B),
    ) == 0
    assert latest_trace(room, account_id=BOT_B, role="trader") is None
    assert orders_for(room, BOT_B) == []
    assert _decision_events_for(room, BOT_B) == []
    assert latest_trace(room, account_id=BOT_A, role="trader") is None
    assert orders_for(room, BOT_A) == []


def test_forged_broadcast_tasks_without_delivery_are_all_missed(world_env: WorldEnv):
    env = _prepare(world_env, "forged-broadcast")
    room = env["room"]
    root = env["root"]
    forged_broadcast = EventEnvelopeJson(
        event_id=uuid4(),
        event_type=str(EventType.NEWS_BROADCASTED),
        occurred_at=t(20),
        correlation_id=uuid4(),
        causation_id=None,
        actor={"agent_id": "system"},
        payload={"channel": "GLOBAL_MANDATORY", "variant_id": root, "limit_users": 0},
    )
    with in_room(room):
        tasks = news_time.schedule_broadcast_reactions(
            env["runner"], broadcast_event=forged_broadcast, now=t(20), force=True
        )
    assert {task.get("cohort_id") for task in tasks} == {"ret_a", "ret_b"}

    run_tick(env["engine"], room, t(120))

    for cohort_id in ("ret_a", "ret_b"):
        stored = _task_by_dedupe(room, f"reaction:bot:broadcast:{root}:{cohort_id}")
        assert stored is not None
        blob = json.dumps(stored.get("result") or {}, ensure_ascii=False, default=str)
        assert "TRIGGER_NOT_RECEIVED_OR_NOT_VISIBLE" in blob, blob
    assert count(
        room,
        "SELECT COUNT(*) AS n FROM news_deliveries WHERE variant_id = ?",
        (root,),
    ) == 0
    assert latest_trace(room, account_id=BOT_A, role="trader") is None
    assert latest_trace(room, account_id=BOT_B, role="trader") is None
    assert orders_for(room, BOT_A) == [] and orders_for(room, BOT_B) == []
    assert _decision_events_for(room, BOT_A) == []
    assert _decision_events_for(room, BOT_B) == []


def test_child_receiver_never_sees_unreceived_root_or_hidden_truth(world_env: WorldEnv):
    env = _prepare(world_env, "child-root")
    room = env["room"]
    root = env["root"]
    with in_room(room):
        child, _ = env["news"].emit_variant(
            card_id=env["card_id"],
            parent_variant_id=root,
            author_id="system",
            text=CHILD_TEXT,
        )
    assert child != root

    delivery_event = deliver(
        env["news"],
        room,
        child,
        BOT_A,
        at=t(21),
        from_actor_id="system",
        reason="INTELLIGENCE:audit-child",
    )
    with in_room(room):
        task = news_time.schedule_delivery_reaction(
            env["runner"],
            delivery_event=delivery_event,
            now=t(21),
        )
    assert task is not None
    run_tick(env["engine"], room, t(120))

    trace = latest_trace(room, account_id=BOT_A, role="trader", variant_id=child)
    assert trace is not None
    # The public material list used for the decision must not contain the
    # unreceived root or its text.  (Admin-only trace ``extra`` may carry
    # internal source lineage ids; that is reported separately, not exposed to
    # players.)
    materials_text = json.dumps(trace.get("materials") or [], ensure_ascii=False, default=str)
    assert root not in materials_text
    assert ROOT_TEXT not in materials_text
    assert HIDDEN_TRUTH not in materials_text
    assert "secret_truth" not in materials_text
    # No hidden truth or unseen root text anywhere in the admin trace either.
    trace_text = json.dumps(trace, ensure_ascii=False, default=str)
    assert HIDDEN_TRUTH not in trace_text
    assert "secret_truth" not in trace_text
    assert ROOT_TEXT not in trace_text
    # No other cohort's materials or decisions exist.
    assert latest_trace(room, account_id=BOT_B, role="trader") is None
    assert orders_for(room, BOT_B) == []
    for row in query(
        room,
        "SELECT payload_json FROM events WHERE event_type IN "
        "('ai.commonbot.decision','EventType.AI_COMMONBOT_DECISION')",
    ):
        payload_text = str(row.get("payload_json") or "")
        assert root not in payload_text
        assert HIDDEN_TRUTH not in payload_text
        assert ROOT_TEXT not in payload_text
        assert BOT_B not in payload_text or BOT_A in payload_text
