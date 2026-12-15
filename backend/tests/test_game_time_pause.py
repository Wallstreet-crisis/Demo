from __future__ import annotations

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
from ifrontier.infra.sqlite.contracts import init_contracts_schema
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore, init_event_store_schema
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services.contracts import ContractService
from ifrontier.services.game_time import (
    pause_room_clock,
    resume_room_clock,
    room_clock_state,
    set_room_clock_speed,
)


EPOCH = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def isolated_clock(tmp_path, monkeypatch):
    room = f"clock-{uuid4().hex[:10]}"
    token = room_id_var.set(room)
    monkeypatch.setattr(sqlite_db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    meta_path = tmp_path / f"{room}-meta.json"
    monkeypatch.setattr(room_meta, "get_room_meta_path", lambda rid: meta_path)
    room_meta.create_or_update_room_meta(
        room_id=room, player_id="user:alice", name="clock test"
    )
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "true")
    monkeypatch.setenv("IF_GAME_EPOCH_UTC", EPOCH.isoformat())
    monkeypatch.setenv("IF_SECONDS_PER_GAME_DAY", "120")
    monkeypatch.setenv("IF_GAME_TIME_SPEED_MULTIPLIER", "1")
    monkeypatch.setenv("IF_HOLIDAY_EVERY_DAYS", "0")
    monkeypatch.setenv("IF_HOLIDAY_LENGTH_DAYS", "0")
    monkeypatch.setenv("IF_GAME_NOW_UTC", EPOCH.isoformat())

    conn = get_connection()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS accounts (
            account_id TEXT PRIMARY KEY,
            owner_type TEXT NOT NULL,
            caste_id TEXT,
            cash REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            total_valuation REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS positions (
            account_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            quantity REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (account_id, symbol)
        );
        CREATE TABLE IF NOT EXISTS ledger_entries (
            entry_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            asset_type TEXT NOT NULL,
            symbol TEXT NOT NULL,
            delta REAL NOT NULL,
            event_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.commit()
    init_contracts_schema()
    init_event_store_schema()
    create_account("user:alice", owner_type="user", initial_cash=100_000.0)
    create_account("user:bob", owner_type="user", initial_cash=10_000.0)
    try:
        yield room
    finally:
        close_connection(room)
        room_id_var.reset(token)


def test_pause_freezes_logical_clock_and_resume_excludes_paused_wall_time(
    isolated_clock: str,
) -> None:
    room = isolated_clock
    t0 = EPOCH + timedelta(seconds=10)
    state = room_clock_state(room_id=room, real_now_utc=t0)
    assert state["paused"] is False
    assert state["logical_now_utc"] == t0.isoformat()

    paused = pause_room_clock(room_id=room, real_now_utc=t0)
    assert paused["paused"] is True
    assert paused["logical_now_utc"] == t0.isoformat()

    # Ten real minutes pass while paused: the room clock and game day do not move.
    later = t0 + timedelta(minutes=10)
    frozen = room_clock_state(room_id=room, real_now_utc=later)
    assert frozen["paused"] is True
    assert frozen["logical_now_utc"] == t0.isoformat()
    assert frozen["seconds_into_day"] == paused["seconds_into_day"]

    resumed = resume_room_clock(room_id=room, real_now_utc=later)
    assert resumed["paused"] is False
    assert resumed["logical_now_utc"] == t0.isoformat()

    after = room_clock_state(
        room_id=room, real_now_utc=later + timedelta(seconds=10)
    )
    assert after["logical_now_utc"] == (t0 + timedelta(seconds=10)).isoformat()

    # Pausing and resuming again are idempotent at the same instant.
    assert pause_room_clock(room_id=room, real_now_utc=later)["paused"] is True
    assert pause_room_clock(room_id=room, real_now_utc=later)["paused"] is True
    assert resume_room_clock(room_id=room, real_now_utc=later)["paused"] is False
    assert resume_room_clock(room_id=room, real_now_utc=later)["paused"] is False


def test_paused_room_delays_contract_interval_until_active_time_passes(
    isolated_clock: str, monkeypatch
) -> None:
    room = isolated_clock
    service = ContractService(SqliteEventStore())
    terms = {
        "rules": [
            {
                "rule_id": "r1",
                "schedule": {
                    "type": "interval",
                    "interval_seconds": 60,
                    "max_runs": 1,
                    "first_run": "after_interval",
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
    }
    contract_id = service.create_contract(
        kind="RULES",
        title="paused interval",
        terms=terms,
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice", "user:bob"],
        actor_id="user:alice",
    )
    service.sign_contract(contract_id=contract_id, signer="user:alice")
    service.sign_contract(contract_id=contract_id, signer="user:bob")
    service.activate_contract(contract_id=contract_id, actor_id="user:alice")

    t30 = EPOCH + timedelta(seconds=30)
    monkeypatch.setenv("IF_GAME_NOW_UTC", t30.isoformat())
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_000.0)

    pause_room_clock(room_id=room, real_now_utc=t30)
    t630 = EPOCH + timedelta(seconds=630)
    monkeypatch.setenv("IF_GAME_NOW_UTC", t630.isoformat())
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_000.0)

    resume_room_clock(room_id=room, real_now_utc=t630)
    monkeypatch.setenv(
        "IF_GAME_NOW_UTC", (EPOCH + timedelta(seconds=650)).isoformat()
    )
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_000.0)

    monkeypatch.setenv(
        "IF_GAME_NOW_UTC", (EPOCH + timedelta(seconds=660)).isoformat()
    )
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_100.0)


def test_pause_requires_game_time_enabled(isolated_clock: str, monkeypatch) -> None:
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "false")
    with pytest.raises(ValueError, match="game time must be enabled"):
        pause_room_clock(room_id=isolated_clock, real_now_utc=EPOCH)


def test_speed_switch_is_continuous_and_persisted_across_reload(
    isolated_clock: str,
) -> None:
    room = isolated_clock
    t10 = EPOCH + timedelta(seconds=10)
    before = room_clock_state(room_id=room, real_now_utc=t10)
    assert before["logical_now_utc"] == t10.isoformat()

    switched = set_room_clock_speed(3.0, room_id=room, real_now_utc=t10)
    # The switch instant is unchanged; there is no historical recalculation.
    assert switched["logical_now_utc"] == t10.isoformat()
    assert switched["time_speed_multiplier"] == pytest.approx(3.0)
    assert switched["anchor_speed_multiplier"] == pytest.approx(3.0)

    t20 = EPOCH + timedelta(seconds=20)
    after = room_clock_state(room_id=room, real_now_utc=t20)
    assert after["logical_now_utc"] == (t10 + timedelta(seconds=30)).isoformat()

    # A fresh config read (simulating restart) uses the persisted anchor.
    from ifrontier.services.game_time import _refresh_room_override_cache

    _refresh_room_override_cache(room)
    reloaded = room_clock_state(room_id=room, real_now_utc=t20)
    assert reloaded["logical_now_utc"] == after["logical_now_utc"]

    # Pause, change speed while paused, then resume: the frozen instant wins.
    t30 = EPOCH + timedelta(seconds=30)
    paused = pause_room_clock(room_id=room, real_now_utc=t30)
    assert paused["paused"] is True
    frozen_logical = paused["logical_now_utc"]
    t630 = EPOCH + timedelta(seconds=660)
    still = room_clock_state(room_id=room, real_now_utc=t630)
    assert still["logical_now_utc"] == frozen_logical
    changed_while_paused = set_room_clock_speed(10.0, room_id=room, real_now_utc=t630)
    assert changed_while_paused["paused"] is True
    assert changed_while_paused["logical_now_utc"] == frozen_logical
    resumed = resume_room_clock(room_id=room, real_now_utc=t630)
    assert resumed["paused"] is False
    assert resumed["logical_now_utc"] == frozen_logical
    after_resume = room_clock_state(
        room_id=room, real_now_utc=t630 + timedelta(seconds=1)
    )
    assert after_resume["logical_now_utc"] == (
        datetime.fromisoformat(frozen_logical) + timedelta(seconds=10)
    ).isoformat()
