"""T · 一个截止点只能有一种经济时间（设计/10 第 2 节固定向量）。

这些测试使用真实临时 SQLite 房间、真实房间时钟（锚点/暂停/调速/持久化）、
真实 ``NewsService`` / ``NewsTickEngine`` / ``scenario_rules`` /
``ContractService`` / ``ContractRuleScheduler``。

生产入口不显式传 ``now``：现实时刻由 ``IF_GAME_NOW_UTC`` 提供，调度器与
规则引擎自行从房间逻辑时钟取时刻。唯一替换掉的是后台机器人对广播的自动
反应（与时间语义无关，避免测试触达真实模型），以及周期性随机新闻投放。

固定向量（房间 A，初始 1x；房间 B 独立 1x 对照）：

    现实 600  1x→4x                逻辑 600  无提前决议/扣款
    现实 610  暂停                 逻辑 640  仍剩 20 秒
    现实 700  暂停中改 2x 并重读   逻辑 640  无新义务；B 正常推进
    现实 710  恢复                 逻辑 640  不补算冻结期
    现实 719  轮询                 逻辑 658  无到期动作
    现实 720  同秒先后两次调度     逻辑 660  子报道与一次应付款各一次
    现实 721  切回 1x 并重读       逻辑 662  不倒退、不重复支付
"""
from __future__ import annotations

import asyncio
import json
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import room_meta
from ifrontier.app.room_meta import create_or_update_room_meta, load_room_meta
from ifrontier.infra.sqlite import db as sqlite_db
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.contracts import get_contract
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.services.contracts import ContractService
from ifrontier.services.game_time import (
    _refresh_room_override_cache,
    room_clock_state,
)
from ifrontier.services.news import NewsService
from ifrontier.services.news_tick import NewsTickEngine
from ifrontier.services.rule_scheduler import ContractRuleScheduler
from ifrontier.services.scenario_rules import get_parent_activity_start


EPOCH = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

WINDOW_SECONDS = 60
PAYMENT_QUANTITY = 100.0
ALICE_INITIAL_CASH = 100_000.0
BOB_INITIAL_CASH = 10_000.0
OWNER = "user:alice"
PAYEE = "user:bob"

_LEGACY_EVENT_NAMES = {
    "NEWS_CARD_CREATED": "news.card_created",
    "NEWS_VARIANT_EMITTED": "news.variant_emitted",
    "NEWS_DELIVERED": "news.delivered",
    "NEWS_BROADCASTED": "news.broadcasted",
    "CONTRACT_ACTIVATED": "contract.activated",
    "CONTRACT_RULE_EXECUTED": "contract.rule_executed",
    "CONTRACT_SETTLED": "contract.settled",
}


def _parse_iso(value: object) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _at(seconds: float) -> datetime:
    return EPOCH + timedelta(seconds=seconds)


def _set_real(monkeypatch: pytest.MonkeyPatch, at: datetime) -> None:
    """控制“现实时刻”；生产入口随后自行换算房间逻辑时间。"""
    monkeypatch.setenv("IF_GAME_NOW_UTC", at.isoformat())


@contextmanager
def _room_scope(room_id: str) -> Iterator[None]:
    token = room_id_var.set(room_id)
    try:
        yield
    finally:
        room_id_var.reset(token)


def _event_member(event_type: object) -> str:
    text = str(event_type or "")
    for member, legacy in _LEGACY_EVENT_NAMES.items():
        if text == legacy:
            return member
    if text.startswith("EventType."):
        return text.rsplit(".", 1)[-1]
    if "." in text:
        return text.rsplit(".", 1)[-1]
    return text


def _events(room_id: str, member: str | None = None) -> list[dict[str, Any]]:
    with _room_scope(room_id):
        rows = get_connection().execute(
            "SELECT event_id, event_type, occurred_at, payload_json, contract_id "
            "FROM events ORDER BY rowid"
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        if member is not None and _event_member(row["event_type"]) != member:
            continue
        out.append(
            {
                "event_id": str(row["event_id"]),
                "event_type": str(row["event_type"]),
                "occurred_at": _parse_iso(row["occurred_at"]),
                "payload": json.loads(row["payload_json"] or "{}"),
                "contract_id": row["contract_id"],
            }
        )
    return out


def _contract_events(room_id: str, contract_id: str, member: str) -> list[dict[str, Any]]:
    return [
        event
        for event in _events(room_id, member)
        if event["contract_id"] == contract_id
        or event["payload"].get("contract_id") == contract_id
    ]


def _child_events(room_id: str, card_id: str, member: str) -> list[dict[str, Any]]:
    return [
        event
        for event in _events(room_id, member)
        if event["payload"].get("card_id") == card_id
    ]


def _clock(room_id: str) -> dict[str, Any]:
    with _room_scope(room_id):
        return room_clock_state(room_id=room_id)


def _has_variant(room_id: str, card_id: str) -> bool:
    with _room_scope(room_id):
        return news_db.has_variant(card_id)


def _main_card(room_id: str, card_id: str):
    with _room_scope(room_id):
        return news_db.get_main_card(card_id)


def _variants(room_id: str, card_id: str) -> list[dict[str, Any]]:
    with _room_scope(room_id):
        return news_db.list_variants_by_card(card_id, limit=100)


def _cash(room_id: str, account_id: str) -> float:
    with _room_scope(room_id):
        return float(get_snapshot(account_id).cash)


def _contract(room_id: str, contract_id: str):
    with _room_scope(room_id):
        return get_contract(contract_id)


def _ledger_for_event(room_id: str, event_id: str) -> list[tuple[str, float]]:
    with _room_scope(room_id):
        rows = get_connection().execute(
            "SELECT account_id, delta FROM ledger_entries WHERE event_id = ? "
            "ORDER BY account_id",
            (event_id,),
        ).fetchall()
    return [(str(row["account_id"]), float(row["delta"])) for row in rows]


def _admin_speed(multiplier: float) -> dict[str, Any]:
    """走管理员时钟接口处理函数；不传 real_now/now。"""
    from ifrontier.app import clock_api

    return asyncio.run(
        clock_api.admin_clock_speed(clock_api.ClockSpeedRequest(multiplier=multiplier))
    )


def _admin_pause() -> dict[str, Any]:
    from ifrontier.app import clock_api

    return asyncio.run(clock_api.admin_clock_pause())


def _admin_resume() -> dict[str, Any]:
    from ifrontier.app import clock_api

    return asyncio.run(clock_api.admin_clock_resume())


def _set_room_speed_via_settings(room_id: str, multiplier: float) -> None:
    """走房间设置更新入口；在暂停中改倍率会触发锚点重算。"""
    create_or_update_room_meta(
        room_id=room_id,
        player_id="UNKNOWN",
        game_settings={"time_speed_multiplier": float(multiplier)},
    )


def _one_time_payment_rule() -> dict[str, Any]:
    return {
        "rule_id": "pay_once",
        "schedule": {
            "type": "interval",
            "interval_seconds": WINDOW_SECONDS,
            "max_runs": 1,
            "first_run": "after_interval",
        },
        "condition": True,
        "actions": {
            "transfers": [
                {
                    "from": OWNER,
                    "to": PAYEE,
                    "asset_type": "CASH",
                    "symbol": "CASH",
                    "quantity": PAYMENT_QUANTITY,
                }
            ]
        },
    }


def _silence_bot(engine: NewsTickEngine) -> None:
    """只关闭与时间语义无关的后台机器人模型反应。"""
    runner = engine._commonbot_emergency_runner

    def _no_reaction(**kwargs: Any) -> list[Any]:
        return []

    async def _no_delivery_reaction(**kwargs: Any) -> list[Any]:
        return []

    runner.maybe_react = _no_reaction  # type: ignore[method-assign]
    runner.react_to_delivery = _no_delivery_reaction  # type: ignore[method-assign]


@dataclass
class _Seed:
    parent_card_id: str
    parent_variant_id: str
    child_card_id: str
    contract_id: str
    started_at: datetime


@dataclass
class _Runtime:
    room_id: str
    engine: NewsTickEngine
    news: NewsService
    contract_service: ContractService
    rule_scheduler: ContractRuleScheduler
    store: SqliteEventStore

    def dispatch(self, *, rounds: int = 1) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """真实调度入口：引擎 now=None + 规则调度器 no-now，顺序执行。"""

        async def _run() -> list[tuple[dict[str, Any], dict[str, Any]]]:
            semaphore = asyncio.Semaphore(1)
            results: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for _ in range(rounds):
                news_result = await self.engine.tick(limit=50)
                contract_ids = await asyncio.to_thread(
                    self.rule_scheduler._fetch_active_contracts_with_rules, limit=50
                )
                stats = await self.rule_scheduler._run_batch(contract_ids, semaphore)
                results.append((news_result, stats))
            return results

        with _room_scope(self.room_id):
            return asyncio.run(_run())


def _make_runtime(room_id: str, *, epoch: datetime) -> _Runtime:
    with _room_scope(room_id):
        store = SqliteEventStore()
        news = NewsService(store)
        engine = NewsTickEngine(
            store,
            news,
            small_news_interval_seconds=10**9,
            chain_interval_seconds=10**9,
        )
        # 防止随机小新闻/事件链干扰固定向量；真实投递与剧情树仍走生产路径。
        future = epoch + timedelta(days=1)
        engine._last_small_news_at = future
        engine._last_chain_at = future
        _silence_bot(engine)
        contract_service = ContractService(store)
        rule_scheduler = ContractRuleScheduler(
            contract_service=contract_service,
            tick_interval_seconds=60.0,
            batch_size=50,
        )
    return _Runtime(
        room_id=room_id,
        engine=engine,
        news=news,
        contract_service=contract_service,
        rule_scheduler=rule_scheduler,
        store=store,
    )


def _reload_runtime(room_id: str, *, epoch: datetime) -> _Runtime:
    """模拟进程卸载：关闭连接、清房间时钟缓存，再从磁盘重读。"""
    close_connection(room_id)
    _refresh_room_override_cache(room_id)
    return _make_runtime(room_id, epoch=epoch)


def _seed_obligations(runtime: _Runtime, *, started_at: datetime) -> _Seed:
    with _room_scope(runtime.room_id):
        parent_card_id, _ = runtime.news.create_card(
            kind="RUMOR",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"timeline": "parent"},
            symbols=["BLUEGOLD"],
            tags=["timeline", "parent"],
            actor_id="system",
        )
        parent_variant_id, _ = runtime.news.emit_variant(
            card_id=parent_card_id,
            author_id="system",
            text="父版本：生产线事故已确认。",
        )
        child_card_id, _ = runtime.news.create_card(
            kind="WORLD_EVENT",
            image_anchor_id=None,
            image_uri=None,
            truth_payload={"timeline": "child"},
            symbols=["BLUEGOLD"],
            tags=["timeline", "child"],
            actor_id="system",
            parent_card_id=parent_card_id,
            scheduled_at=started_at.isoformat(),
            activation_prob=1.0,
            success_criteria={
                "world_v1": {
                    "min_window_seconds": WINDOW_SECONDS,
                    "min_cash": {"account_id": OWNER, "amount": 50_000},
                    "active_symbol": "BLUEGOLD",
                }
            },
            scenario_id=f"scenario:{uuid4()}",
        )
        # 父版本在逻辑 600 真正投递（写入 delivery 与 news.delivered 事件）。
        runtime.news.deliver_variant(
            variant_id=parent_variant_id,
            to_player_id=OWNER,
            from_actor_id="system",
            visibility_level="NORMAL",
            delivery_reason="DIRECT",
        )
        contract_id = runtime.contract_service.create_contract(
            kind="RULES",
            title="满 60 秒首付一次",
            terms={"rules": [_one_time_payment_rule()]},
            parties=[OWNER, PAYEE],
            required_signers=[OWNER, PAYEE],
            actor_id=OWNER,
        )
        runtime.contract_service.sign_contract(contract_id=contract_id, signer=OWNER)
        runtime.contract_service.sign_contract(contract_id=contract_id, signer=PAYEE)
        runtime.contract_service.activate_contract(contract_id=contract_id, actor_id=OWNER)
    return _Seed(
        parent_card_id=parent_card_id,
        parent_variant_id=parent_variant_id,
        child_card_id=child_card_id,
        contract_id=contract_id,
        started_at=started_at,
    )


def _assert_parent_delivered(room_id: str, seed: _Seed) -> None:
    deliveries = _child_events(room_id, seed.parent_card_id, "NEWS_DELIVERED")
    deliveries = [
        event
        for event in deliveries
        if event["payload"].get("variant_id") == seed.parent_variant_id
    ]
    assert len(deliveries) == 1
    assert deliveries[0]["occurred_at"] == seed.started_at
    assert _parse_iso(deliveries[0]["payload"]["delivered_at"]) == seed.started_at
    # 干预窗口起点取真实投递/广播的业务时间（事件 occurred_at），而非墙钟投递行。
    with _room_scope(room_id):
        assert get_parent_activity_start(seed.parent_card_id) == seed.started_at


def _assert_no_obligations(runtime: _Runtime, seed: _Seed) -> None:
    room = runtime.room_id
    _assert_parent_delivered(room, seed)

    assert not _has_variant(room, seed.child_card_id)
    child = _main_card(room, seed.child_card_id)
    assert child is not None
    assert child.scenario_outcome is None
    assert not child.is_suppressed
    assert _child_events(room, seed.child_card_id, "NEWS_VARIANT_EMITTED") == []
    assert _child_events(room, seed.child_card_id, "NEWS_BROADCASTED") == []

    contract = _contract(room, seed.contract_id)
    assert contract.status == "ACTIVE"
    assert contract.activated_at == seed.started_at.isoformat()
    assert contract.rule_state == {}
    assert _contract_events(room, seed.contract_id, "CONTRACT_RULE_EXECUTED") == []
    assert _contract_events(room, seed.contract_id, "CONTRACT_SETTLED") == []

    assert _cash(room, OWNER) == pytest.approx(ALICE_INITIAL_CASH)
    assert _cash(room, PAYEE) == pytest.approx(BOB_INITIAL_CASH)


def _assert_obligations_fired_once(runtime: _Runtime, seed: _Seed, *, at: datetime) -> None:
    """子报道、广播、一次应付款各恰好生效一次，且都落在逻辑到期秒。"""
    room = runtime.room_id
    started = seed.started_at
    _assert_parent_delivered(room, seed)

    # 合同在逻辑 600 激活，到期秒只有一次规则执行与一次结算。
    activation_events = _contract_events(room, seed.contract_id, "CONTRACT_ACTIVATED")
    assert len(activation_events) == 1
    assert activation_events[0]["occurred_at"] == started
    assert _parse_iso(activation_events[0]["payload"]["activated_at"]) == started
    contract = _contract(room, seed.contract_id)
    assert contract.status == "SETTLED"
    assert contract.activated_at == started.isoformat()
    assert contract.rule_state == {
        "pay_once": {"runs": 1, "last_run_at": at.isoformat()}
    }

    rule_events = _contract_events(room, seed.contract_id, "CONTRACT_RULE_EXECUTED")
    assert len(rule_events) == 1
    rule_event = rule_events[0]
    assert rule_event["occurred_at"] == at
    assert rule_event["payload"]["executed"] is True
    assert _parse_iso(rule_event["payload"]["executed_at"]) == at
    settlement_event_id = str(rule_event["payload"]["settlement_event_id"] or "")
    assert settlement_event_id
    ledger = _ledger_for_event(room, settlement_event_id)
    assert sorted(ledger) == sorted([(OWNER, -PAYMENT_QUANTITY), (PAYEE, PAYMENT_QUANTITY)])

    # 规则耗尽后 run_rules 直接把状态置为 SETTLED（不额外写 contract.settled 事件）；
    # 这里断言没有违约/重复，且规则事件与账本各只有一次。
    assert _contract_events(room, seed.contract_id, "CONTRACT_DEFAULTED") == []

    assert _cash(room, OWNER) == pytest.approx(ALICE_INITIAL_CASH - PAYMENT_QUANTITY)
    assert _cash(room, PAYEE) == pytest.approx(BOB_INITIAL_CASH + PAYMENT_QUANTITY)

    # 子报道：一条成功变体、一次广播、一次广播投递，业务时间均为逻辑 660。
    assert len(_variants(room, seed.child_card_id)) == 1
    child = _main_card(room, seed.child_card_id)
    assert child is not None
    assert child.scenario_outcome == "SUCCESS"
    assert not child.is_suppressed

    emitted = _child_events(room, seed.child_card_id, "NEWS_VARIANT_EMITTED")
    assert len(emitted) == 1
    assert emitted[0]["occurred_at"] == at
    assert _parse_iso(emitted[0]["payload"]["created_at"]) == at

    broadcasted = _child_events(room, seed.child_card_id, "NEWS_BROADCASTED")
    assert len(broadcasted) == 1
    assert broadcasted[0]["occurred_at"] == at
    assert _parse_iso(broadcasted[0]["payload"]["broadcasted_at"]) == at
    assert broadcasted[0]["payload"]["delivered_count"] == 1

    child_delivered = _child_events(room, seed.child_card_id, "NEWS_DELIVERED")
    assert len(child_delivered) == 1
    assert child_delivered[0]["occurred_at"] == at
    assert _parse_iso(child_delivered[0]["payload"]["delivered_at"]) == at
    assert child_delivered[0]["payload"]["delivery_reason"] == "BROADCAST"
    assert child_delivered[0]["payload"]["to_player_id"] == OWNER


def _drive_news_scheduler_once(engine: NewsTickEngine) -> dict[str, Any]:
    """运行真实 NewsTickScheduler 循环一轮，并记录它传给引擎的参数。

    生产循环调用 ``tick(now=None, limit=...)``；这里只包一层以便首轮后停止
    循环并检查参数，不做任何时间注入。
    """
    from ifrontier.services.news_tick_scheduler import NewsTickScheduler

    observed: dict[str, Any] = {}
    original_tick = engine.tick

    async def _recording_tick(*args: Any, **kwargs: Any) -> dict[str, Any]:
        observed["args"] = args
        observed["kwargs"] = dict(kwargs)
        result = await original_tick(*args, **kwargs)
        observed["result"] = result
        scheduler._stop.set()
        return result

    async def _noop_broadcast(event: dict[str, Any]) -> None:
        observed.setdefault("broadcasts", []).append(event)

    scheduler = NewsTickScheduler(
        tick_engine=engine,
        tick_interval_seconds=60.0,
        batch_size=50,
        broadcaster=_noop_broadcast,
        bypass_human_gate=True,
    )
    engine.tick = _recording_tick  # type: ignore[method-assign]
    try:
        asyncio.run(scheduler._run_loop())
    finally:
        engine.tick = original_tick  # type: ignore[method-assign]
    return observed


def _drive_rule_scheduler_once(service: ContractService) -> dict[str, Any]:
    """运行真实 ContractRuleScheduler 循环一轮；``run_rules`` 不显式传 now。"""
    observed: dict[str, Any] = {}
    scheduler = ContractRuleScheduler(
        contract_service=service,
        tick_interval_seconds=60.0,
        batch_size=50,
    )
    original_run_batch = scheduler._run_batch

    async def _recording_run_batch(contract_ids, semaphore):
        observed["contract_ids"] = list(contract_ids)
        stats = await original_run_batch(contract_ids, semaphore)
        observed["stats"] = stats
        scheduler._stop.set()
        return stats

    scheduler._run_batch = _recording_run_batch  # type: ignore[method-assign]
    asyncio.run(scheduler._run_loop())
    return observed


@pytest.fixture
def timeline_env(tmp_path, monkeypatch):
    rooms = (
        f"timeline-a-{uuid4().hex[:8]}",
        f"timeline-b-{uuid4().hex[:8]}",
    )
    monkeypatch.setattr(sqlite_db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(
        room_meta, "get_room_meta_path", lambda rid: tmp_path / f"{rid}-meta.json"
    )
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "true")
    monkeypatch.setenv("IF_GAME_EPOCH_UTC", EPOCH.isoformat())
    monkeypatch.setenv("IF_SECONDS_PER_GAME_DAY", "120")
    monkeypatch.setenv("IF_GAME_TIME_SPEED_MULTIPLIER", "1")
    monkeypatch.setenv("IF_HOLIDAY_EVERY_DAYS", "0")
    monkeypatch.setenv("IF_HOLIDAY_LENGTH_DAYS", "0")
    monkeypatch.setenv("IF_GAME_NOW_UTC", EPOCH.isoformat())

    token = room_id_var.set(rooms[0])
    try:
        for room in rooms:
            with _room_scope(room):
                create_or_update_room_meta(
                    room_id=room,
                    player_id=OWNER,
                    name=f"timeline {room}",
                    game_settings={
                        "game_time_enabled": True,
                        "game_epoch_utc": EPOCH.isoformat(),
                        "seconds_per_game_day": 120,
                        "time_speed_multiplier": 1.0,
                        "holiday_every_days": 0,
                        "holiday_length_days": 0,
                    },
                )
                init_schema()
                create_account(OWNER, owner_type="user", initial_cash=ALICE_INITIAL_CASH)
                create_account(PAYEE, owner_type="user", initial_cash=BOB_INITIAL_CASH)
                news_db.create_user(OWNER)
        yield rooms
    finally:
        for room in rooms:
            close_connection(room)
            _refresh_room_override_cache(room)
        room_id_var.reset(token)


def test_fixed_vector_room_a_timeline_with_room_b_control(
    timeline_env, monkeypatch
) -> None:
    room_a, room_b = timeline_env
    activation_at = _at(600)
    due_at = _at(660)

    # ── 现实 600：两房间都在 1x 下于逻辑 600 投递父版本并激活合同 ──────────
    _set_real(monkeypatch, _at(600))
    runtime_a = _make_runtime(room_a, epoch=EPOCH)
    runtime_b = _make_runtime(room_b, epoch=EPOCH)
    seed_a = _seed_obligations(runtime_a, started_at=activation_at)
    seed_b = _seed_obligations(runtime_b, started_at=activation_at)
    assert _parse_iso(_clock(room_a)["logical_now_utc"]) == activation_at
    assert _parse_iso(_clock(room_b)["logical_now_utc"]) == activation_at
    for room, seed in ((room_a, seed_a), (room_b, seed_b)):
        assert _contract(room, seed.contract_id).activated_at == activation_at.isoformat()
        assert _contract(room, seed.contract_id).status == "ACTIVE"

    # 1x → 4x：切换瞬间逻辑时间不变。
    with _room_scope(room_a):
        state = _admin_speed(4.0)
    assert state["paused"] is False
    assert state["time_speed_multiplier"] == pytest.approx(4.0)
    assert _parse_iso(state["logical_now_utc"]) == activation_at

    news_a, stats_a = runtime_a.dispatch()[0]
    news_b, stats_b = runtime_b.dispatch()[0]
    assert _parse_iso(news_a["now"]) == activation_at
    assert _parse_iso(news_b["now"]) == activation_at
    assert stats_a["candidates"] == 1 and stats_a["completed"] == 1
    assert stats_b["candidates"] == 1 and stats_b["completed"] == 1
    _assert_no_obligations(runtime_a, seed_a)
    _assert_no_obligations(runtime_b, seed_b)

    # ── 现实 610：A 暂停在逻辑 640（剩 20 秒）；B 仍以 1x 推进 ─────────────
    _set_real(monkeypatch, _at(610))
    with _room_scope(room_a):
        paused = _admin_pause()
    assert paused["paused"] is True
    assert paused["time_speed_multiplier"] == pytest.approx(4.0)
    assert _parse_iso(paused["logical_now_utc"]) == _at(640)

    news_a, stats_a = runtime_a.dispatch()[0]
    assert _parse_iso(news_a["now"]) == _at(640)
    assert stats_a["candidates"] == 1
    _assert_no_obligations(runtime_a, seed_a)

    b_state = _clock(room_b)
    assert b_state["paused"] is False
    assert _parse_iso(b_state["logical_now_utc"]) == _at(610)
    news_b, stats_b = runtime_b.dispatch()[0]
    assert _parse_iso(news_b["now"]) == _at(610)
    _assert_no_obligations(runtime_b, seed_b)

    # ── 现实 660：A 仍冻结在 640 时，B（1x）到 660 并各自只生效一次 ────────
    _set_real(monkeypatch, _at(660))
    a_state = _clock(room_a)
    assert a_state["paused"] is True
    assert _parse_iso(a_state["logical_now_utc"]) == _at(640)
    b_state = _clock(room_b)
    assert b_state["paused"] is False
    assert _parse_iso(b_state["logical_now_utc"]) == due_at
    news_b, stats_b = runtime_b.dispatch()[0]
    assert _parse_iso(news_b["now"]) == due_at
    assert stats_b["candidates"] == 1 and stats_b["completed"] == 1
    _assert_obligations_fired_once(runtime_b, seed_b, at=due_at)
    # 未对 A 发起调度：A 的边界保持冻结，不因现实时间经过 660 而补算。
    _assert_no_obligations(runtime_a, seed_a)

    # ── 现实 700：A 暂停中经房间设置改 2x，卸载重读；B 正常推进到 700 ─────
    _set_real(monkeypatch, _at(700))
    a_state = _clock(room_a)
    assert a_state["paused"] is True
    assert _parse_iso(a_state["logical_now_utc"]) == _at(640)
    assert _parse_iso(_clock(room_b)["logical_now_utc"]) == _at(700)

    _set_room_speed_via_settings(room_a, 2.0)
    meta = load_room_meta(room_a)
    assert meta is not None
    assert meta.game_settings.game_time_paused is True
    assert meta.game_settings.time_speed_multiplier == pytest.approx(2.0)
    assert meta.game_settings.game_clock_anchor_speed_multiplier == pytest.approx(2.0)
    assert _parse_iso(meta.game_settings.game_clock_anchor_logical_utc) == _at(640)
    assert _parse_iso(meta.game_settings.game_clock_anchor_real_utc) == _at(700)

    runtime_a = _reload_runtime(room_a, epoch=EPOCH)
    runtime_b = _reload_runtime(room_b, epoch=EPOCH)
    a_state = _clock(room_a)
    assert a_state["paused"] is True
    assert a_state["time_speed_multiplier"] == pytest.approx(2.0)
    assert _parse_iso(a_state["logical_now_utc"]) == _at(640)
    b_state = _clock(room_b)
    assert b_state["paused"] is False
    assert b_state["time_speed_multiplier"] == pytest.approx(1.0)
    assert _parse_iso(b_state["logical_now_utc"]) == _at(700)

    news_a, stats_a = runtime_a.dispatch()[0]
    assert _parse_iso(news_a["now"]) == _at(640)
    assert stats_a["candidates"] == 1
    _assert_no_obligations(runtime_a, seed_a)

    news_b, stats_b = runtime_b.dispatch()[0]
    assert _parse_iso(news_b["now"]) == _at(700)
    assert stats_b["candidates"] == 0
    _assert_obligations_fired_once(runtime_b, seed_b, at=due_at)

    # ── 现实 710：恢复 A；冻结期间不计入，逻辑仍 640 ─────────────────────
    _set_real(monkeypatch, _at(710))
    with _room_scope(room_a):
        resumed = _admin_resume()
    assert resumed["paused"] is False
    assert resumed["time_speed_multiplier"] == pytest.approx(2.0)
    assert _parse_iso(resumed["logical_now_utc"]) == _at(640)

    news_a, stats_a = runtime_a.dispatch()[0]
    assert _parse_iso(news_a["now"]) == _at(640)
    assert stats_a["candidates"] == 1
    _assert_no_obligations(runtime_a, seed_a)
    news_b, stats_b = runtime_b.dispatch()[0]
    assert _parse_iso(news_b["now"]) == _at(710)
    assert stats_b["candidates"] == 0
    _assert_obligations_fired_once(runtime_b, seed_b, at=due_at)

    # ── 现实 719：A 逻辑 658，窗口/首期都还差 2 秒，无到期动作 ────────────
    _set_real(monkeypatch, _at(719))
    a_state = _clock(room_a)
    assert a_state["paused"] is False
    assert _parse_iso(a_state["logical_now_utc"]) == _at(658)
    news_a, stats_a = runtime_a.dispatch()[0]
    assert _parse_iso(news_a["now"]) == _at(658)
    assert stats_a["candidates"] == 1
    _assert_no_obligations(runtime_a, seed_a)

    # ── 现实 720：逻辑 660，同秒先后触发两次调度 ─────────────────────────
    _set_real(monkeypatch, _at(720))
    assert _parse_iso(_clock(room_a)["logical_now_utc"]) == due_at
    rounds = runtime_a.dispatch(rounds=2)
    assert len(rounds) == 2
    for news_result, _stats in rounds:
        assert _parse_iso(news_result["now"]) == due_at

    first_news, first_stats = rounds[0]
    second_news, second_stats = rounds[1]
    assert first_stats["candidates"] == 1
    assert first_stats["completed"] == 1
    assert second_stats["candidates"] == 0
    first_event_names = [_event_member(e.get("event_type")) for e in first_news["spawned_events"]]
    child_emitted = [
        e
        for e in first_news["spawned_events"]
        if _event_member(e.get("event_type")) == "NEWS_VARIANT_EMITTED"
        and e.get("payload", {}).get("card_id") == seed_a.child_card_id
    ]
    child_broadcast = [
        e
        for e in first_news["spawned_events"]
        if _event_member(e.get("event_type")) == "NEWS_BROADCASTED"
        and e.get("payload", {}).get("card_id") == seed_a.child_card_id
    ]
    assert child_emitted and child_broadcast
    assert "CONTRACT_RULE_EXECUTED" not in first_event_names
    assert second_news["spawned_events"] == []
    _assert_obligations_fired_once(runtime_a, seed_a, at=due_at)

    # ── 现实 721：A 逻辑 662；切回 1x、重读后不倒退也不重复支付 ──────────
    _set_real(monkeypatch, _at(721))
    pre_switch = _clock(room_a)
    assert _parse_iso(pre_switch["logical_now_utc"]) == _at(662)
    assert pre_switch["time_speed_multiplier"] == pytest.approx(2.0)

    _set_room_speed_via_settings(room_a, 1.0)
    post_switch = _clock(room_a)
    assert post_switch["time_speed_multiplier"] == pytest.approx(1.0)
    assert _parse_iso(post_switch["logical_now_utc"]) == _at(662)

    runtime_a = _reload_runtime(room_a, epoch=EPOCH)
    reloaded = _clock(room_a)
    assert reloaded["paused"] is False
    assert reloaded["time_speed_multiplier"] == pytest.approx(1.0)
    assert _parse_iso(reloaded["logical_now_utc"]) == _at(662)

    event_ids_before = {event["event_id"] for event in _events(room_a)}
    news_a, stats_a = runtime_a.dispatch()[0]
    assert _parse_iso(news_a["now"]) == _at(662)
    assert stats_a["candidates"] == 0
    assert {event["event_id"] for event in _events(room_a)} == event_ids_before
    _assert_obligations_fired_once(runtime_a, seed_a, at=due_at)

    # 对照房间 B 在 721 也不重复支付/重复发稿。
    assert _parse_iso(_clock(room_b)["logical_now_utc"]) == _at(721)
    news_b, stats_b = runtime_b.dispatch()[0]
    assert _parse_iso(news_b["now"]) == _at(721)
    assert stats_b["candidates"] == 0
    _assert_obligations_fired_once(runtime_b, seed_b, at=due_at)

    # 1x 生效：再经过 1 个现实秒，逻辑只前进 1 秒。
    _set_real(monkeypatch, _at(722))
    assert _parse_iso(_clock(room_a)["logical_now_utc"]) == _at(663)


def test_production_schedulers_without_explicit_now_use_room_clock(
    timeline_env, monkeypatch
) -> None:
    """漏测保护：不传 now 时，生产调度循环必须走房间时钟而非墙钟/现实时间。

    把房间冻结在逻辑 1000，再删除 ``IF_GAME_NOW_UTC``：此后若任一入口退回
    墙钟或现实时间，就会越过 60 秒窗口并立即付款/发稿。真实调度循环仍只调用
    ``tick(now=None, ...)`` 与 ``run_rules(...actor_id='system:tick')``。
    """
    room_a, _room_b = timeline_env
    started_at = _at(1000)
    _set_real(monkeypatch, started_at)
    runtime = _make_runtime(room_a, epoch=EPOCH)
    seed = _seed_obligations(runtime, started_at=started_at)

    with _room_scope(room_a):
        paused = _admin_pause()
    assert paused["paused"] is True
    assert _parse_iso(paused["logical_now_utc"]) == started_at

    # 去掉可模拟的现实时间源；房间仍暂停在逻辑 1000，墙钟已远在其后。
    monkeypatch.delenv("IF_GAME_NOW_UTC", raising=False)

    news_observed = _drive_news_scheduler_once(runtime.engine)
    rule_observed = _drive_rule_scheduler_once(runtime.contract_service)

    # 生产调度器没有把 now 传给引擎；引擎默认取房间逻辑时钟。
    assert news_observed["args"] == ()
    assert news_observed["kwargs"].get("now") is None
    assert news_observed["kwargs"].get("limit") == 50
    assert _parse_iso(news_observed["result"]["now"]) == started_at

    # 规则调度器确实选中了这份合约并执行了 run_rules（无 now 参数）。
    assert seed.contract_id in rule_observed["contract_ids"]
    assert rule_observed["stats"]["candidates"] == 1
    assert rule_observed["stats"]["completed"] == 1
    assert rule_observed["stats"]["failed"] == 0

    # 冻结在逻辑 1000：窗口与首期都未满，不能产生子报道或扣款。
    _assert_no_obligations(runtime, seed)
