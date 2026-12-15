from __future__ import annotations

import asyncio
import pytest
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.infra.sqlite.securities import upsert_security
from ifrontier.services.news import NewsService
from ifrontier.services.news_tick import NewsTickEngine


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture(autouse=True)
def isolated_room(tmp_path, monkeypatch):
    room = f"scenario-{uuid4()}"
    token = db.room_id_var.set(room)
    monkeypatch.setattr(db, "_get_db_path", lambda room_id: tmp_path / f"{room_id}.db")
    try:
        yield
    finally:
        db.close_connection(room)
        db.room_id_var.reset(token)


def _engine() -> NewsTickEngine:
    init_schema()
    store = SqliteEventStore()
    return NewsTickEngine(event_store=store, news_service=NewsService(store))


def _card(
    *,
    scheduled_at: datetime,
    world_v1: dict | None = None,
    failure_outcome: dict | None = None,
    activation_prob: float = 1.0,
    parent_card_id: str | None = None,
    text: str = "success text",
    kind: str = "RUMOR",
) -> str:
    card_id = f"scenario:{uuid4()}"
    success_criteria = {"world_v1": world_v1} if world_v1 is not None else {}
    news_db.save_news(
        card_id=card_id,
        kind=kind,
        publisher_id="system",
        text=text,
        symbols=["BLUEGOLD"],
        tags=["scenario"],
        parent_card_id=parent_card_id,
        activation_prob=activation_prob,
        scheduled_at=scheduled_at.astimezone(timezone.utc).isoformat(),
        success_criteria=success_criteria,
        failure_outcome=failure_outcome,
        scenario_id=f"scenario:{uuid4()}",
    )
    return card_id


def _variant(card_id: str, variant_id: str | None = None, text: str = "parent") -> str:
    vid = variant_id or f"variant:{uuid4()}"
    news_db.save_news(
        card_id=card_id,
        variant_id=vid,
        kind="RUMOR",
        publisher_id="system",
        text=text,
        symbols=["BLUEGOLD"],
    )
    return vid


def _deliver(card_id: str, variant_id: str, at: datetime) -> None:
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT INTO news_deliveries(delivery_id, card_id, variant_id, to_player_id, "
            "from_actor_id, visibility_level, delivery_reason, delivered_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"delivery:{uuid4()}",
                card_id,
                variant_id,
                f"user:{uuid4()}",
                "system",
                "NORMAL",
                "TEST",
                at.astimezone(timezone.utc).isoformat(),
            ),
        )


def _broadcast_event(
    card_id: str, variant_id: str, at: datetime, *, event_type: str = "news.broadcasted"
) -> None:
    import json

    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT INTO events(event_id, event_type, occurred_at, payload_json, actor_json, "
            "actor_user_id) VALUES (?, ?, ?, ?, ?, ?)",
            (
                f"evt:{uuid4()}",
                event_type,
                at.astimezone(timezone.utc).isoformat(),
                json.dumps({"card_id": card_id, "variant_id": variant_id}),
                json.dumps({"user_id": "system"}),
                "system",
            ),
        )


def _tick(engine: NewsTickEngine, now: datetime, limit: int = 50) -> list[dict]:
    return asyncio.run(engine._tick_scenario_cards(now=now, limit=limit))


def _main(card_id: str):
    return news_db.get_main_card(card_id)


def test_legacy_card_without_world_v1_still_emits() -> None:
    engine = _engine()
    now = _now()
    card_id = _card(scheduled_at=now - timedelta(seconds=1))
    events = _tick(engine, now)
    assert any(e.get("payload", {}).get("card_id") == card_id for e in events)
    assert news_db.has_variant(card_id)
    assert _main(card_id).scenario_outcome == "SUCCESS"


def test_min_window_waits_for_real_delivery_and_accepts_legacy_broadcast_enum() -> None:
    engine = _engine()
    now = _now()
    parent_id = _card(scheduled_at=now - timedelta(hours=1))
    parent_variant = _variant(parent_id)
    child_id = _card(
        scheduled_at=now - timedelta(seconds=1),
        parent_card_id=parent_id,
        world_v1={"min_window_seconds": 30},
    )
    # 只有 variant emit，没有真实投递/广播：不能启动窗口。
    assert _tick(engine, now) == []
    assert not news_db.has_variant(child_id)

    delivered_at = now - timedelta(seconds=10)
    _deliver(parent_id, parent_variant, delivered_at)
    # 模拟 now 未满窗口。
    assert _tick(engine, now) == []
    assert not news_db.has_variant(child_id)
    # 模拟 now 满窗口后成功发布。
    events = _tick(engine, delivered_at + timedelta(seconds=30))
    assert events
    assert news_db.has_variant(child_id)

    # 仅存在旧枚举广播事件也应视为真实广播开始。
    parent2 = _card(scheduled_at=now - timedelta(hours=1))
    pv2 = _variant(parent2)
    child2 = _card(
        scheduled_at=now - timedelta(seconds=1),
        parent_card_id=parent2,
        world_v1={"min_window_seconds": 20},
    )
    broadcast_at = now - timedelta(seconds=5)
    _broadcast_event(parent2, pv2, broadcast_at, event_type="EventType.NEWS_BROADCASTED")
    assert not news_db.has_variant(child2)
    _tick(engine, broadcast_at + timedelta(seconds=20))
    assert news_db.has_variant(child2)


def test_world_conditions_all_satisfied_emit_success() -> None:
    engine = _engine()
    now = _now()
    account_id = f"scenario_acct_{uuid4().hex}"
    create_account(account_id, owner_type="user", initial_cash=1500.0)
    required_card = f"required:{uuid4()}"
    excluded_card = f"excluded:{uuid4()}"
    _broadcast_event(required_card, f"v:{uuid4()}", now - timedelta(seconds=5))

    card_id = _card(
        scheduled_at=now - timedelta(seconds=1),
        world_v1={
            "min_cash": {"account_id": account_id, "amount": 1000},
            "active_symbol": "BLUEGOLD",
            "requires_broadcast_card": required_card,
            "excludes_broadcast_card": excluded_card,
        },
    )
    _tick(engine, now)
    assert news_db.has_variant(card_id)
    assert _main(card_id).scenario_outcome == "SUCCESS"
    assert float(get_snapshot(account_id).cash) == 1500.0


def test_world_condition_failure_uses_text_and_blocks_subtree() -> None:
    engine = _engine()
    now = _now()
    account_id = f"scenario_acct_{uuid4().hex}"
    create_account(account_id, owner_type="user", initial_cash=100.0)
    parent_id = _card(
        scheduled_at=now - timedelta(seconds=1),
        world_v1={"min_cash": {"account_id": account_id, "amount": 1000}},
        text="should not appear",
        failure_outcome={"text": "condition failed text"},
    )
    child_id = _card(
        scheduled_at=now - timedelta(seconds=1),
        parent_card_id=parent_id,
        text="child success",
    )
    _tick(engine, now)
    variants = news_db.list_variants_by_card(parent_id)
    assert len(variants) == 1
    assert variants[0]["text"] == "condition failed text"
    assert _main(parent_id).scenario_outcome == "FAILURE"
    assert not _main(parent_id).is_suppressed
    assert not news_db.has_variant(child_id)

    _tick(engine, now + timedelta(seconds=1))
    assert not news_db.has_variant(child_id)
    assert _main(child_id).is_suppressed


def test_world_condition_failure_silent_suppresses_and_fail_closes_on_bad_condition() -> None:
    engine = _engine()
    now = _now()
    halted = f"HALT_{uuid4().hex[:8]}"
    upsert_security(symbol=halted, sector="TEST", status="HALTED", seed_price=10.0)

    card_a = _card(
        scheduled_at=now - timedelta(seconds=1),
        world_v1={"active_symbol": halted},
    )
    card_b = _card(
        scheduled_at=now - timedelta(seconds=1),
        world_v1={"min_cash": "bad-shape"},
    )
    card_c = _card(
        scheduled_at=now - timedelta(seconds=1),
        world_v1={"min_window_seconds": "not-a-number"},
    )
    _tick(engine, now, limit=10)
    for cid in (card_a, card_b, card_c):
        assert not news_db.has_variant(cid)
        main = _main(cid)
        assert main.is_suppressed
        assert main.scenario_outcome == "SUPPRESSED"


def test_excludes_broadcast_respects_simulated_now_and_both_event_enums() -> None:
    engine = _engine()
    now = _now()
    excluded_card = f"excluded:{uuid4()}"
    _broadcast_event(
        excluded_card,
        f"v:{uuid4()}",
        now - timedelta(seconds=1),
        event_type="EventType.NEWS_BROADCASTED",
    )
    card_id = _card(
        scheduled_at=now - timedelta(seconds=1),
        world_v1={"excludes_broadcast_card": excluded_card},
    )
    _tick(engine, now)
    assert not news_db.has_variant(card_id)
    assert _main(card_id).is_suppressed


def test_zero_probability_never_emits_and_duplicate_tick_does_not_repeat(monkeypatch) -> None:
    engine = _engine()
    now = _now()
    import random

    monkeypatch.setattr(random, "random", lambda: 0.0)
    card_zero = _card(
        scheduled_at=now - timedelta(seconds=1),
        activation_prob=0.0,
        failure_outcome={"text": "zero probability text"},
    )
    _tick(engine, now)
    assert news_db.list_variants_by_card(card_zero)[0]["text"] == "zero probability text"
    # 再次 tick 不重复触发。
    _tick(engine, now)
    assert len(news_db.list_variants_by_card(card_zero)) == 1

    card_ok = _card(scheduled_at=now - timedelta(seconds=1), activation_prob=1.0)
    _tick(engine, now)
    _tick(engine, now)
    assert len(news_db.list_variants_by_card(card_ok)) == 1


def test_pending_starvation_skips_blocked_earlier_cards() -> None:
    engine = _engine()
    now = _now()
    # 更早的 pending 卡被父节点/未来时间阻塞，limit=1 仍应找到后面的到期卡。
    blocked_parent = _card(scheduled_at=now + timedelta(hours=2))
    _card(
        scheduled_at=now - timedelta(minutes=30),
        parent_card_id=blocked_parent,
        text="waiting on parent",
    )
    _card(scheduled_at=now + timedelta(hours=1), text="future")
    due_card = _card(scheduled_at=now - timedelta(seconds=1), text="due later")
    _tick(engine, now, limit=1)
    assert news_db.has_variant(due_card)


def test_failed_public_decision_only_broadcasts_alternative():
    engine = _engine()
    now = _now()
    card = _card(scheduled_at=now, kind="WORLD_EVENT", world_v1={"min_cahs": 1},
                 failure_outcome={"text": "The auction was cancelled."})
    _tick(engine, now)
    _tick(engine, now)
    assert _main(card).scenario_outcome == "FAILURE"
    assert [r.text for r in news_db.list_news()] == ["The auction was cancelled."]
