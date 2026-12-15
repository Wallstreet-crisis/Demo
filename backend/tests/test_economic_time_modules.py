"""P0-2: unified economic-clock semantics across contracts, news, scenario and market.

These integration tests use a real temporary SQLite room, the real room clock
(anchor/pause/speed) and ``economic_now``.  No model or network call is made:
the news tick test suppresses the initial chain spawn and seeds no news users,
so the periodic spawn only writes cards/variants.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import room_meta
from ifrontier.infra.sqlite import db as sqlite_db
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.contracts import get_contract
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.infra.sqlite.market import get_candles, list_trades
from ifrontier.infra.sqlite.orders import load_order
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.infra.sqlite.securities import upsert_security
from ifrontier.services.contracts import ContractService
from ifrontier.services.game_time import (
    economic_now,
    load_game_time_config_from_env,
    pause_room_clock,
    resume_room_clock,
    room_clock_state,
    set_room_clock_speed,
)
from ifrontier.services.market_session import MarketPhase, get_market_session
from ifrontier.services.matching import submit_limit_order
from ifrontier.services.news import NewsService
from ifrontier.services.news_tick import NewsTickEngine


EPOCH = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def economic_room(tmp_path, monkeypatch):
    room = f"econtime-{uuid4().hex[:10]}"
    token = room_id_var.set(room)
    monkeypatch.setattr(sqlite_db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(
        room_meta, "get_room_meta_path", lambda rid: tmp_path / f"{rid}-meta.json"
    )
    room_meta.create_or_update_room_meta(
        room_id=room, player_id="user:alice", name="economic time"
    )
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "true")
    monkeypatch.setenv("IF_GAME_EPOCH_UTC", EPOCH.isoformat())
    monkeypatch.setenv("IF_SECONDS_PER_GAME_DAY", "120")
    monkeypatch.setenv("IF_GAME_TIME_SPEED_MULTIPLIER", "1")
    monkeypatch.setenv("IF_HOLIDAY_EVERY_DAYS", "0")
    monkeypatch.setenv("IF_HOLIDAY_LENGTH_DAYS", "0")
    monkeypatch.setenv("IF_GAME_NOW_UTC", EPOCH.isoformat())

    init_schema()
    create_account("user:alice", owner_type="user", initial_cash=100_000.0)
    create_account("user:bob", owner_type="user", initial_cash=10_000.0)
    try:
        yield room
    finally:
        close_connection(room)
        room_id_var.reset(token)


def _set_real(monkeypatch, real_now: datetime) -> None:
    monkeypatch.setenv("IF_GAME_NOW_UTC", real_now.isoformat())


def _parse_iso(value: object) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _is_event_type(event_type: object, legacy: str, enum_member: str) -> bool:
    text = str(event_type or "")
    return text == legacy or text.endswith(f".{enum_member}")


def _events(contract_id: str) -> list[tuple[str, str, str]]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT event_type, occurred_at, payload_json FROM events "
        "WHERE contract_id = ? ORDER BY rowid",
        (contract_id,),
    ).fetchall()
    return [(str(r["event_type"]), str(r["occurred_at"]), str(r["payload_json"])) for r in rows]


def _interval_rule(*, interval: int = 60, max_runs: int = 2) -> list[dict]:
    return [
        {
            "rule_id": "r1",
            "schedule": {
                "type": "interval",
                "interval_seconds": interval,
                "max_runs": max_runs,
            },
            "condition": True,
            "actions": {
                "transfers": [
                    {
                        "from": "user:alice",
                        "to": "user:bob",
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": 100.0,
                    }
                ]
            },
        }
    ]


def test_contract_lifecycle_and_interval_follow_paused_and_accelerated_clock(
    economic_room: str, monkeypatch
) -> None:
    room = economic_room
    service = ContractService(SqliteEventStore())

    # Wall clock is 2026-12, logical epoch is 2026-01-01: every lifecycle stamp
    # must come from the room clock, not the wall clock.
    contract_id = service.create_contract(
        kind="RULES",
        title="economic clock interval",
        terms={"rules": _interval_rule()},
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice", "user:bob"],
        actor_id="user:alice",
    )
    service.sign_contract(contract_id=contract_id, signer="user:alice")
    service.sign_contract(contract_id=contract_id, signer="user:bob")
    service.activate_contract(contract_id=contract_id, actor_id="user:alice")

    contract = get_contract(contract_id)
    assert contract.created_at == EPOCH.isoformat()
    assert contract.updated_at == EPOCH.isoformat()
    assert contract.activated_at == EPOCH.isoformat()

    lifecycle = {
        "CONTRACT_CREATED": "created_at",
        "CONTRACT_SIGNED": "signed_at",
        "CONTRACT_ACTIVATED": "activated_at",
    }
    events = _events(contract_id)
    for event_type, occurred_at, payload in events:
        assert occurred_at == EPOCH.isoformat(), (event_type, occurred_at)
        member = event_type.rsplit(".", 1)[-1]
        if member in lifecycle:
            field = lifecycle[member]
            assert _parse_iso(json.loads(payload)[field]) == EPOCH

    # First immediate interval run at logical T.
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_100.0)
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1

    # Pause at real T+30 => logical freezes at T+30.
    _set_real(monkeypatch, EPOCH + timedelta(seconds=30))
    pause_room_clock(room_id=room, real_now_utc=EPOCH + timedelta(seconds=30))
    _set_real(monkeypatch, EPOCH + timedelta(seconds=630))
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_100.0)
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1

    # Speed switch while paused: the frozen instant is preserved (no history rewrite).
    set_room_clock_speed(2.0, room_id=room, real_now_utc=EPOCH + timedelta(seconds=630))
    assert room_clock_state(room_id=room, real_now_utc=EPOCH + timedelta(seconds=630))[
        "logical_now_utc"
    ] == (EPOCH + timedelta(seconds=30)).isoformat()
    resume_room_clock(room_id=room, real_now_utc=EPOCH + timedelta(seconds=630))

    # 15 real seconds at 2x => logical T+60: the second interval run is due.
    _set_real(monkeypatch, EPOCH + timedelta(seconds=645))
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_200.0)
    contract = get_contract(contract_id)
    assert contract.rule_state["r1"]["runs"] == 2
    assert contract.rule_state["r1"]["last_run_at"] == (
        EPOCH + timedelta(seconds=60)
    ).isoformat()
    assert contract.status == "SETTLED"
    assert contract.updated_at == (EPOCH + timedelta(seconds=60)).isoformat()

    executed = [
        (occurred_at, payload)
        for event_type, occurred_at, payload in _events(contract_id)
        if _is_event_type(event_type, "contract.rule_executed", "CONTRACT_RULE_EXECUTED")
    ]
    assert executed[-1][0] == (EPOCH + timedelta(seconds=60)).isoformat()
    assert _parse_iso(json.loads(executed[-1][1])["executed_at"]) == EPOCH + timedelta(
        seconds=60
    )


def test_news_tick_freezes_when_paused_and_honors_explicit_now(
    economic_room: str, monkeypatch
) -> None:
    store = SqliteEventStore()
    service = NewsService(store)
    engine = NewsTickEngine(
        store,
        service,
        small_news_interval_seconds=60,
        chain_interval_seconds=10**9,
    )
    # Keep this scheduling test deterministic: suppress the one-off chain spawn
    # so no MAJOR_EVENT broadcast can wake bot reactions.
    engine._last_chain_at = EPOCH + timedelta(days=1)

    # Initial tick at logical epoch spawns one small news card + variant.
    first = asyncio.run(engine.tick(limit=50))
    assert first["now"] == EPOCH.isoformat()
    assert first["spawned_events"]
    cards_after_first = len(news_db.list_all_cards(limit=500))

    # Pause at logical T; 300 real seconds pass but news scheduling must freeze.
    pause_room_clock(room_id=economic_room, real_now_utc=EPOCH)
    _set_real(monkeypatch, EPOCH + timedelta(seconds=300))
    paused = asyncio.run(engine.tick(limit=50))
    assert paused["now"] == EPOCH.isoformat()
    assert paused["spawned_events"] == []
    assert len(news_db.list_all_cards(limit=500)) == cards_after_first

    # Resume at real T+300; the paused wall time is excluded from logical elapsed.
    resume_room_clock(room_id=economic_room, real_now_utc=EPOCH + timedelta(seconds=300))
    _set_real(monkeypatch, EPOCH + timedelta(seconds=330))
    not_yet = asyncio.run(engine.tick(limit=50))
    assert not_yet["now"] == (EPOCH + timedelta(seconds=30)).isoformat()
    assert not_yet["spawned_events"] == []

    # 60 logical seconds after the last spawn: small news spawns again.
    _set_real(monkeypatch, EPOCH + timedelta(seconds=360))
    due = asyncio.run(engine.tick(limit=50))
    assert due["now"] == (EPOCH + timedelta(seconds=60)).isoformat()
    created = [
        e
        for e in due["spawned_events"]
        if _is_event_type(e.get("event_type"), "news.card_created", "NEWS_CARD_CREATED")
    ]
    assert created
    card_ev = created[0]
    assert _parse_iso(card_ev["occurred_at"]) == EPOCH + timedelta(seconds=60)
    assert _parse_iso(card_ev["payload"]["created_at"]) == EPOCH + timedelta(seconds=60)
    stored = news_db.get_main_card(card_ev["payload"]["card_id"])
    assert stored.published_at == (EPOCH + timedelta(seconds=60)).isoformat()

    # Explicit now overrides the frozen room clock without moving it.
    _set_real(monkeypatch, EPOCH + timedelta(seconds=400))
    pause_room_clock(room_id=economic_room, real_now_utc=EPOCH + timedelta(seconds=400))
    _set_real(monkeypatch, EPOCH + timedelta(seconds=1000))
    frozen = asyncio.run(engine.tick(limit=50))
    assert frozen["now"] == (EPOCH + timedelta(seconds=100)).isoformat()
    assert frozen["spawned_events"] == []

    explicit_now = EPOCH + timedelta(seconds=130)
    explicit = asyncio.run(engine.tick(now=explicit_now, limit=50))
    assert explicit["now"] == explicit_now.isoformat()
    explicit_created = [
        e
        for e in explicit["spawned_events"]
        if _is_event_type(e.get("event_type"), "news.card_created", "NEWS_CARD_CREATED")
    ]
    assert explicit_created
    assert _parse_iso(explicit_created[0]["occurred_at"]) == explicit_now
    assert _parse_iso(explicit_created[0]["payload"]["created_at"]) == explicit_now

    # Default tick still uses the frozen room clock, so the explicit jump did not
    # move the room clock or make the frozen instant spawn again.
    after = asyncio.run(engine.tick(limit=50))
    assert after["now"] == (EPOCH + timedelta(seconds=100)).isoformat()
    assert after["spawned_events"] == []


def test_news_chain_omen_schedule_freezes_with_room_clock(
    economic_room: str, monkeypatch
) -> None:
    store = SqliteEventStore()
    service = NewsService(store)
    engine = NewsTickEngine(
        store,
        service,
        small_news_interval_seconds=10**9,
        chain_interval_seconds=10**9,
    )
    # Suppress automatic spawn; this test drives one explicit chain (no users,
    # zero grants, T0 far in the future => only omen phase, no bot reactions).
    engine._last_small_news_at = EPOCH + timedelta(days=1)
    engine._last_chain_at = EPOCH + timedelta(days=1)
    started = engine.start_chain(
        kind="MAJOR_EVENT",
        actor_id="system",
        t0_seconds=3600,
        omen_interval_seconds=60,
        abort_probability=0.0,
        grant_count=0,
        seed=7,
        symbols=["BLUEGOLD"],
    )
    assert started["t0_at"] == EPOCH + timedelta(seconds=3600)

    first = asyncio.run(engine.tick(limit=50))
    first_actions = [a for c in first["chains"] for a in c["actions"]]
    assert any(a["type"] == "omen_emitted" for a in first_actions)

    # Pause at logical T: 300 real seconds pass, no omen may be emitted.
    pause_room_clock(room_id=economic_room, real_now_utc=EPOCH)
    _set_real(monkeypatch, EPOCH + timedelta(seconds=300))
    paused = asyncio.run(engine.tick(limit=50))
    paused_actions = [a for c in paused["chains"] for a in c["actions"]]
    assert not any(a["type"] == "omen_emitted" for a in paused_actions)

    # Resume at real T+300; 60 real seconds later logical T+60: omen due again.
    resume_room_clock(room_id=economic_room, real_now_utc=EPOCH + timedelta(seconds=300))
    _set_real(monkeypatch, EPOCH + timedelta(seconds=360))
    due = asyncio.run(engine.tick(limit=50))
    due_actions = [a for c in due["chains"] for a in c["actions"]]
    assert any(a["type"] == "omen_emitted" for a in due_actions)


def test_news_market_shelf_expiry_uses_logical_clock(
    economic_room: str, monkeypatch
) -> None:
    service = NewsService(SqliteEventStore())
    initial = service.generate_market_shelf(
        player_id="user:alice", player_net_worth=10_000.0, shelf_size=1
    )
    assert initial["items"]
    initial_expiry = EPOCH + timedelta(hours=1)
    assert _parse_iso(initial["expires_at"]) == initial_expiry

    # Two wall-clock hours pass while paused: the shelf must not expire.
    pause_room_clock(room_id=economic_room, real_now_utc=EPOCH)
    _set_real(monkeypatch, EPOCH + timedelta(hours=2))
    frozen = service.generate_market_shelf(
        player_id="user:alice", player_net_worth=10_000.0, shelf_size=1
    )
    assert _parse_iso(frozen["expires_at"]) == initial_expiry

    # Resume at real T+2h, then advance 3601 logical seconds: shelf refreshes.
    resume_room_clock(room_id=economic_room, real_now_utc=EPOCH + timedelta(hours=2))
    _set_real(monkeypatch, EPOCH + timedelta(hours=2, seconds=3601))
    logical_after = EPOCH + timedelta(seconds=3601)
    refreshed = service.generate_market_shelf(
        player_id="user:alice", player_net_worth=10_000.0, shelf_size=1
    )
    assert _parse_iso(refreshed["expires_at"]) == logical_after + timedelta(hours=1)


def test_scenario_window_and_broadcast_conditions_follow_logical_event_time(
    economic_room: str, monkeypatch
) -> None:
    store = SqliteEventStore()
    service = NewsService(store)
    engine = NewsTickEngine(store, service)

    # Broadcast condition first (anchor is still the epoch, so real T+5/T+15 are
    # valid logical snapshots): a broadcast event at logical T+10 must not
    # satisfy an excludes condition at T+5, but must at T+15.
    _set_real(monkeypatch, EPOCH + timedelta(seconds=10))
    broadcast_card_id, _ = service.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={},
        symbols=["BLUEGOLD"],
        tags=["scenario"],
        actor_id="system",
    )
    broadcast_variant_id, _ = service.emit_variant(
        card_id=broadcast_card_id, author_id="system", text="broadcast"
    )
    service.broadcast_variant(
        variant_id=broadcast_variant_id,
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id="system",
    )

    early_id, _ = service.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={},
        symbols=["BLUEGOLD"],
        tags=["scenario"],
        actor_id="system",
        scheduled_at=EPOCH.isoformat(),
        success_criteria={"world_v1": {"excludes_broadcast_card": broadcast_card_id}},
    )
    _set_real(monkeypatch, EPOCH + timedelta(seconds=5))
    asyncio.run(engine._tick_scenario_cards(now=economic_now(), limit=20))
    assert news_db.has_variant(early_id)
    assert news_db.get_main_card(early_id).scenario_outcome == "SUCCESS"

    late_id, _ = service.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={},
        symbols=["BLUEGOLD"],
        tags=["scenario"],
        actor_id="system",
        scheduled_at=EPOCH.isoformat(),
        success_criteria={"world_v1": {"excludes_broadcast_card": broadcast_card_id}},
    )
    _set_real(monkeypatch, EPOCH + timedelta(seconds=15))
    asyncio.run(engine._tick_scenario_cards(now=economic_now(), limit=20))
    assert not news_db.has_variant(late_id)
    assert news_db.get_main_card(late_id).is_suppressed

    # Parent card gets a real delivery at logical T (the delivery row keeps wall
    # time; the event row carries the logical business time).
    _set_real(monkeypatch, EPOCH)
    parent_id, _ = service.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={},
        symbols=["BLUEGOLD"],
        tags=["scenario"],
        actor_id="system",
        scheduled_at=(EPOCH - timedelta(seconds=10)).isoformat(),
    )
    parent_variant_id, _ = service.emit_variant(
        card_id=parent_id, author_id="system", text="parent"
    )
    service.deliver_variant(
        variant_id=parent_variant_id,
        to_player_id="user:alice",
        from_actor_id="system",
        visibility_level="NORMAL",
        delivery_reason="TEST",
    )

    child_id, _ = service.create_card(
        kind="RUMOR",
        image_anchor_id=None,
        image_uri=None,
        truth_payload={},
        symbols=["BLUEGOLD"],
        tags=["scenario"],
        actor_id="system",
        parent_card_id=parent_id,
        scheduled_at=(EPOCH - timedelta(seconds=5)).isoformat(),
        success_criteria={"world_v1": {"min_window_seconds": 30}},
    )

    # T+20: window not elapsed yet.
    _set_real(monkeypatch, EPOCH + timedelta(seconds=20))
    assert asyncio.run(engine._tick_scenario_cards(now=economic_now(), limit=20)) == []
    assert not news_db.has_variant(child_id)

    # Pause at T+20: real time advances 1000s, window must stay frozen.
    pause_room_clock(room_id=economic_room, real_now_utc=EPOCH + timedelta(seconds=20))
    _set_real(monkeypatch, EPOCH + timedelta(seconds=1020))
    assert asyncio.run(engine._tick_scenario_cards(now=economic_now(), limit=20)) == []
    assert not news_db.has_variant(child_id)

    # Resume at real T+1020; 15 more real seconds => logical T+35, window completes.
    resume_room_clock(room_id=economic_room, real_now_utc=EPOCH + timedelta(seconds=1020))
    _set_real(monkeypatch, EPOCH + timedelta(seconds=1035))
    events = asyncio.run(engine._tick_scenario_cards(now=economic_now(), limit=20))
    assert events
    assert news_db.has_variant(child_id)
    assert news_db.get_main_card(child_id).scenario_outcome == "SUCCESS"
    assert _parse_iso(events[0]["occurred_at"]) == EPOCH + timedelta(seconds=35)


def test_market_session_and_matching_times_follow_logical_clock(
    economic_room: str, monkeypatch
) -> None:
    room = economic_room
    upsert_security(symbol="ECONTIME", sector="TEST", status="TRADABLE", seed_price=10.0)
    create_account("user:buyer", owner_type="user", initial_cash=100_000.0)
    create_account("user:seller1", owner_type="user", initial_cash=0.0)
    create_account("user:seller2", owner_type="user", initial_cash=0.0)
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?)",
            ("user:seller1", "ECONTIME", 100.0),
        )
        conn.execute(
            "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?)",
            ("user:seller2", "ECONTIME", 100.0),
        )

    # Logical T+10: day 0, second 10.
    _set_real(monkeypatch, EPOCH + timedelta(seconds=10))
    session = get_market_session(cfg=load_game_time_config_from_env())
    assert session.enabled is True
    assert session.phase == MarketPhase.TRADING
    assert (session.game_day_index, session.seconds_into_day) == (0, 10)

    # Pause at real T+10: day/second stay frozen even 60 real seconds later.
    pause_room_clock(room_id=room, real_now_utc=EPOCH + timedelta(seconds=10))
    _set_real(monkeypatch, EPOCH + timedelta(seconds=70))
    frozen = get_market_session(cfg=load_game_time_config_from_env())
    assert (frozen.game_day_index, frozen.seconds_into_day) == (0, 10)

    # While paused, two SELL orders share the same logical created_at.  Matching
    # must still be deterministic FIFO by insertion order (rowid tie-break).
    sell1_id, sell1_matches = submit_limit_order(
        account_id="user:seller1", symbol="ECONTIME", side="SELL", price=10.0, quantity=10.0
    )
    sell2_id, sell2_matches = submit_limit_order(
        account_id="user:seller2", symbol="ECONTIME", side="SELL", price=10.0, quantity=10.0
    )
    assert sell1_matches == [] and sell2_matches == []
    buyer_id, matches = submit_limit_order(
        account_id="user:buyer", symbol="ECONTIME", side="BUY", price=10.0, quantity=15.0
    )
    assert len(matches) == 2
    paused_at = EPOCH + timedelta(seconds=10)
    for match in matches:
        assert match.executed_event.occurred_at == paused_at
    assert load_order(sell1_id).created_at == paused_at.isoformat()
    assert load_order(sell2_id).created_at == paused_at.isoformat()
    assert load_order(buyer_id).created_at == paused_at.isoformat()

    # FIFO: seller1 (first inserted) fills 10, seller2 fills 5.
    assert get_snapshot("user:seller1").cash == pytest.approx(100.0)
    assert get_snapshot("user:seller2").cash == pytest.approx(50.0)
    assert get_snapshot("user:buyer").cash == pytest.approx(100_000.0 - 150.0)

    trades = list_trades(symbol="ECONTIME", limit=10)
    assert {t.event_id for t in trades} == {str(m.executed_event.event_id) for m in matches}
    assert all(t.occurred_at == paused_at.isoformat() for t in trades)

    # Speed switch while paused (2x), resume at real T+70, then real T+130 => logical T+130:
    # day 1, second 10 (previous day's trades must still be visible to candles).
    set_room_clock_speed(2.0, room_id=room, real_now_utc=EPOCH + timedelta(seconds=70))
    resume_room_clock(room_id=room, real_now_utc=EPOCH + timedelta(seconds=70))
    _set_real(monkeypatch, EPOCH + timedelta(seconds=130))
    session = get_market_session(cfg=load_game_time_config_from_env())
    assert (session.game_day_index, session.seconds_into_day) == (1, 10)

    # Close the remaining 5 shares of seller2's ask at logical T+130.
    sell2_order = load_order(sell2_id)
    assert sell2_order is not None and sell2_order.quantity_remaining == pytest.approx(5.0)
    _, later_matches = submit_limit_order(
        account_id="user:buyer", symbol="ECONTIME", side="BUY", price=10.0, quantity=5.0
    )
    assert len(later_matches) == 1
    later_at = EPOCH + timedelta(seconds=130)
    assert later_matches[0].executed_event.occurred_at == later_at

    trades = list_trades(symbol="ECONTIME", limit=10)
    assert any(t.occurred_at == later_at.isoformat() for t in trades)
    assert all(t.occurred_at in {paused_at.isoformat(), later_at.isoformat()} for t in trades)

    candles = get_candles(symbol="ECONTIME", interval_seconds=60, limit=100)
    assert len(candles) == 2
    assert candles[-1].bucket_start == (EPOCH + timedelta(seconds=120)).isoformat()
    assert candles[-1].close == pytest.approx(10.0)

    # Holiday phase is derived from the same logical game_day_index.
    monkeypatch.setenv("IF_HOLIDAY_EVERY_DAYS", "1")
    monkeypatch.setenv("IF_HOLIDAY_LENGTH_DAYS", "1")
    holiday = get_market_session(cfg=load_game_time_config_from_env())
    assert holiday.game_day_index == 1
    assert holiday.phase == MarketPhase.HOLIDAY
