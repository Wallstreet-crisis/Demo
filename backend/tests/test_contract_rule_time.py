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
from ifrontier.infra.sqlite.contracts import get_contract, init_contracts_schema
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore, init_event_store_schema
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services import contracts as contracts_module
from ifrontier.services.contract_rules import should_run
from ifrontier.services.contracts import ContractService
from ifrontier.services.game_time import (
    GameTimeConfig,
    game_time_logical_now,
    set_room_clock_speed,
)


EPOCH = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    room = f"rule-time-{uuid4().hex}"
    token = room_id_var.set(room)
    monkeypatch.setattr(sqlite_db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(room_meta, "get_room_meta_path", lambda rid: tmp_path / f"{rid}-meta.json")
    room_meta.create_or_update_room_meta(room_id=room, player_id="user:alice", name="rule time")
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


def _set_room_clock(monkeypatch, *, now: datetime, speed: float = 1.0) -> None:
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "true")
    monkeypatch.setenv("IF_GAME_EPOCH_UTC", EPOCH.isoformat())
    monkeypatch.setenv("IF_GAME_NOW_UTC", now.isoformat())
    monkeypatch.setenv("IF_SECONDS_PER_GAME_DAY", "120")
    monkeypatch.setenv("IF_GAME_TIME_SPEED_MULTIPLIER", str(speed))
    monkeypatch.setenv("IF_HOLIDAY_EVERY_DAYS", "0")
    monkeypatch.setenv("IF_HOLIDAY_LENGTH_DAYS", "0")


def _service() -> ContractService:
    return ContractService(SqliteEventStore())


def _interval_rule(
    *, interval: int = 60, max_runs: int = 2, first_run: str | None = None
) -> list[dict]:
    schedule = {
        "type": "interval",
        "interval_seconds": interval,
        "max_runs": max_runs,
    }
    if first_run is not None:
        schedule["first_run"] = first_run
    return [
        {
            "rule_id": "r1",
            "schedule": schedule,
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


def _active_interval_contract(service: ContractService, *, rules: list[dict], title: str) -> str:
    contract_id = service.create_contract(
        kind="RULES",
        title=title,
        terms={"rules": rules},
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice", "user:bob"],
        actor_id="user:alice",
    )
    service.sign_contract(contract_id=contract_id, signer="user:alice")
    service.sign_contract(contract_id=contract_id, signer="user:bob")
    service.activate_contract(contract_id=contract_id, actor_id="user:alice")
    return contract_id


def test_should_run_accepts_z_offset_and_naive_legacy_timestamps() -> None:
    schedule = {"type": "interval", "interval_seconds": 60, "max_runs": 2}
    assert should_run(
        schedule,
        {"runs": 1, "last_run_at": "2026-01-01T00:00:00Z"},
        now="2026-01-01T00:01:00+00:00",
    )
    assert not should_run(
        schedule,
        {"runs": 1, "last_run_at": "2026-01-01T00:00:00Z"},
        now=EPOCH + timedelta(seconds=59),
    )
    assert should_run(
        schedule,
        {"runs": 1, "last_run_at": "2026-01-01T00:00:00"},  # legacy naive = UTC
        now=EPOCH + timedelta(seconds=60),
    )


def test_should_run_rejects_invalid_time_instead_of_running_immediately() -> None:
    schedule = {"type": "interval", "interval_seconds": 60, "max_runs": 2}
    with pytest.raises(ValueError, match="last_run_at"):
        should_run(
            schedule,
            {"runs": 1, "last_run_at": "not-a-time"},
            now=EPOCH + timedelta(seconds=3600),
        )
    with pytest.raises(ValueError, match="now"):
        should_run(
            schedule,
            {"runs": 1, "last_run_at": EPOCH},
            now="also-bad",
        )


def test_first_run_policy_defaults_immediate_and_can_wait_one_interval() -> None:
    legacy = {"type": "interval", "interval_seconds": 60, "max_runs": 2}
    assert should_run(legacy, {}, now=EPOCH, activated_at=EPOCH)

    delayed = {
        "type": "interval",
        "interval_seconds": 60,
        "max_runs": 2,
        "first_run": "after_interval",
    }
    assert not should_run(
        delayed, {}, now=EPOCH + timedelta(seconds=59), activated_at=EPOCH
    )
    assert should_run(
        delayed, {}, now=EPOCH + timedelta(seconds=60), activated_at=EPOCH
    )
    assert not should_run(delayed, {}, now=EPOCH + timedelta(seconds=60))

    with pytest.raises(ValueError, match="first_run"):
        should_run(
            {**delayed, "first_run": "whenever"},
            {},
            now=EPOCH,
            activated_at=EPOCH,
        )


def test_interval_boundaries_with_room_clock_and_settlement(
    isolated_db: str, monkeypatch
) -> None:
    _set_room_clock(monkeypatch, now=EPOCH)
    service = _service()
    contract_id = _active_interval_contract(
        service, rules=_interval_rule(max_runs=2), title="boundaries"
    )
    assert get_contract(contract_id).activated_at == EPOCH.isoformat()

    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_100.0)
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1

    monkeypatch.setenv("IF_GAME_NOW_UTC", (EPOCH + timedelta(seconds=59)).isoformat())
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_100.0)
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1
    assert get_contract(contract_id).status == "ACTIVE"

    monkeypatch.setenv("IF_GAME_NOW_UTC", (EPOCH + timedelta(seconds=60)).isoformat())
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_200.0)
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 2
    assert get_contract(contract_id).status == "SETTLED"

    monkeypatch.setenv("IF_GAME_NOW_UTC", (EPOCH + timedelta(seconds=61)).isoformat())
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_200.0)
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 2


def test_after_interval_waits_from_activation_not_first_poll(
    isolated_db: str, monkeypatch
) -> None:
    _set_room_clock(monkeypatch, now=EPOCH)
    service = _service()
    contract_id = _active_interval_contract(
        service,
        rules=_interval_rule(max_runs=1, first_run="after_interval"),
        title="wait one period",
    )

    monkeypatch.setenv("IF_GAME_NOW_UTC", (EPOCH + timedelta(seconds=59)).isoformat())
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_000.0)
    assert get_contract(contract_id).rule_state == {}

    monkeypatch.setenv("IF_GAME_NOW_UTC", (EPOCH + timedelta(seconds=60)).isoformat())
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_100.0)
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1
    assert get_contract(contract_id).status == "SETTLED"


def test_speed_switch_restart_and_clock_rollback_do_not_double_pay(
    isolated_db: str, monkeypatch
) -> None:
    _set_room_clock(monkeypatch, now=EPOCH, speed=1.0)
    service = _service()
    contract_id = _active_interval_contract(
        service, rules=_interval_rule(max_runs=3), title="clock changes"
    )
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_100.0)

    # At real T+30 switch from 1x to 2x: the switch instant stays logical T+30.
    t30 = EPOCH + timedelta(seconds=30)
    monkeypatch.setenv("IF_GAME_NOW_UTC", t30.isoformat())
    set_room_clock_speed(2.0, room_id=isolated_db, real_now_utc=t30)
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_100.0)
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 1

    # Real T+60 at 2x => logical T+90: the second run is due.
    monkeypatch.setenv(
        "IF_GAME_NOW_UTC", (EPOCH + timedelta(seconds=60)).isoformat()
    )
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_200.0)
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 2

    # Re-enter the same logical second after a restart: no double payment.
    close_connection(isolated_db)
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_200.0)
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 2

    # Roll the wall clock back to T+50 => logical T+70, before last_run_at T+90.
    monkeypatch.setenv(
        "IF_GAME_NOW_UTC", (EPOCH + timedelta(seconds=50)).isoformat()
    )
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_200.0)
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 2

    # Another full interval after the last logical run makes the third due.
    monkeypatch.setenv(
        "IF_GAME_NOW_UTC", (EPOCH + timedelta(seconds=120)).isoformat()
    )
    service.run_rules(contract_id=contract_id, actor_id="user:alice")
    assert get_snapshot("user:bob").cash == pytest.approx(10_300.0)
    assert get_contract(contract_id).rule_state["r1"]["runs"] == 3
    assert get_contract(contract_id).status == "SETTLED"


def test_two_configs_with_different_speed_derive_independent_logical_clocks() -> None:
    now = EPOCH + timedelta(seconds=10)
    slow = GameTimeConfig(
        enabled=True,
        epoch_utc=EPOCH,
        seconds_per_game_day=120,
        trading_ratio=0.85,
        closing_buffer_ratio=0.15,
        holiday_every_days=0,
        holiday_length_days=0,
        time_speed_multiplier=1.0,
    )
    fast = GameTimeConfig(
        enabled=True,
        epoch_utc=EPOCH,
        seconds_per_game_day=120,
        trading_ratio=0.85,
        closing_buffer_ratio=0.15,
        holiday_every_days=0,
        holiday_length_days=0,
        time_speed_multiplier=3.0,
    )
    assert game_time_logical_now(cfg=slow, real_now_utc=now) == EPOCH + timedelta(seconds=10)
    assert game_time_logical_now(cfg=fast, real_now_utc=now) == EPOCH + timedelta(seconds=30)
