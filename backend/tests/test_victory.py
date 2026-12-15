from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import room_meta as room_meta_module
from ifrontier.app.room_meta import RoomGameSettings, create_or_update_room_meta, load_room_meta
from ifrontier.infra.sqlite import db as db_module
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.ledger import create_account
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.services.victory import (
    BANKRUPTCY_REVIVAL_THRESHOLD,
    BANKRUPTCY_THRESHOLD,
    PlayerStatus,
    VictoryService,
)


@pytest.fixture
def isolated_room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    rooms_dir = tmp_path / "rooms"

    def _db_path(room_id: str) -> Path:
        room_dir = rooms_dir / room_id
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    def _meta_path(room_id: str) -> Path:
        if room_id == "default":
            return tmp_path / "data" / "meta.json"
        return rooms_dir / room_id / "meta.json"

    monkeypatch.setattr(db_module, "_get_db_path", _db_path)
    monkeypatch.setattr(room_meta_module, "get_rooms_dir", lambda: rooms_dir)
    monkeypatch.setattr(room_meta_module, "get_room_meta_path", _meta_path)

    room_id = f"victory_test_{uuid.uuid4().hex[:8]}"
    token = room_id_var.set(room_id)
    init_schema()
    try:
        yield room_id
    finally:
        room_id_var.reset(token)
        close_connection(room_id)


def _update_account(account_id: str, *, cash: float | None = None, status: str | None = None) -> None:
    conn = get_connection()
    with conn:
        if cash is not None:
            conn.execute(
                "UPDATE accounts SET cash = ? WHERE account_id = ?",
                (float(cash), account_id.lower()),
            )
        if status is not None:
            conn.execute(
                "UPDATE accounts SET status = ? WHERE account_id = ?",
                (status, account_id.lower()),
            )


def _account_status(account_id: str) -> str:
    row = get_connection().execute(
        "SELECT status FROM accounts WHERE account_id = ?", (account_id.lower(),)
    ).fetchone()
    return str(row["status"])


def _elapsed_start(seconds: int = 3600) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def test_room_game_settings_round_trip_persists_time_limit(isolated_room: str) -> None:
    room_id = isolated_room
    meta = create_or_update_room_meta(
        room_id=room_id,
        player_id="user:creator",
        name="Test Room",
        game_settings=RoomGameSettings(time_limit_seconds=1800, mass_bankruptcy_mode=False),
        ensure_game_started=True,
    )

    reloaded = load_room_meta(room_id)
    assert reloaded is not None
    assert reloaded.game_started_at is not None
    assert reloaded.game_settings.time_limit_seconds == 1800
    assert reloaded.game_settings.mass_bankruptcy_mode is False
    assert meta.game_settings.time_limit_seconds == 1800


def test_settlement_thresholds_include_boundaries_and_hysteresis(isolated_room: str) -> None:
    assert BANKRUPTCY_THRESHOLD == 2720.0
    assert BANKRUPTCY_REVIVAL_THRESHOLD == 3000.0

    svc = VictoryService()
    cases = [
        ("active_at_exact_2720", 2720.0, "ACTIVE", "BANKRUPT"),
        ("active_below_2720", 2719.99, "ACTIVE", "BANKRUPT"),
        ("active_zero", 0.0, "ACTIVE", "BANKRUPT"),
        ("active_above_2720", 2720.01, "ACTIVE", "ACTIVE"),
        ("bankrupt_at_exact_2720", 2720.0, "BANKRUPT", "BANKRUPT"),
        ("bankrupt_below_revival", 2999.99, "BANKRUPT", "BANKRUPT"),
        ("bankrupt_at_exact_3000", 3000.0, "BANKRUPT", "ACTIVE"),
        ("bankrupt_above_3000", 3000.01, "BANKRUPT", "ACTIVE"),
    ]
    for account_id, cash, initial_status, expected in cases:
        create_account(account_id, "user", cash, "WORKING")
        if initial_status != "ACTIVE":
            _update_account(account_id, status=initial_status)

        result = svc.update_player_settlement(account_id)

        assert result["status"] == expected, account_id
        assert result["achievement"] is None, account_id
        assert result["valuation"] == pytest.approx(cash), account_id
        assert _account_status(account_id) == expected, account_id


def test_settlement_keeps_spectator_status(isolated_room: str) -> None:
    svc = VictoryService()
    cases = [
        ("spectator_zero", 0.0),
        ("spectator_rich", 9_000_000_000.0),
    ]
    for account_id, cash in cases:
        create_account(account_id, "user", cash, "WORKING")
        _update_account(account_id, status="SPECTATOR")

        result = svc.update_player_settlement(account_id)

        assert result["status"] == PlayerStatus.SPECTATOR.value, account_id
        assert result["achievement"] is None, account_id
        assert result["valuation"] == pytest.approx(cash), account_id
        assert _account_status(account_id) == "SPECTATOR", account_id


def test_settlement_rejudges_legacy_winner_and_retired_by_assets(isolated_room: str) -> None:
    svc = VictoryService()
    cases = [
        ("legacy_winner_rich", 1_500_000.0, "WINNER", "ACTIVE"),
        ("legacy_winner_at_bankrupt_line", 2720.0, "WINNER", "BANKRUPT"),
        ("legacy_retired_rich", 2_500_000.0, "RETIRED", "ACTIVE"),
        ("legacy_retired_poor", 100.0, "RETIRED", "BANKRUPT"),
    ]
    for account_id, cash, legacy_status, expected in cases:
        create_account(account_id, "user", cash, "WORKING")
        _update_account(account_id, status=legacy_status)

        result = svc.update_player_settlement(account_id)

        assert result["status"] == expected, account_id
        assert result["achievement"] is None, account_id
        assert _account_status(account_id) == expected, account_id


def test_settlement_never_awards_victory_for_wealthy_any_caste(isolated_room: str) -> None:
    svc = VictoryService()
    cases = [
        ("working_rich", 1_100_000.0, "WORKING", "ACTIVE"),
        ("working_tycoon", 1_600_000_000.0, "WORKING", "ACTIVE"),
        ("middle_rich", 2_100_000.0, "MIDDLE", "ACTIVE"),
        ("middle_tycoon", 50_000_000.0, "MIDDLE", "ACTIVE"),
        ("elite_philosopher_range", 4_000.0, "ELITE", "ACTIVE"),
        ("elite_old_range_top", 4_999.99, "ELITE", "ACTIVE"),
        ("elite_at_old_floor", 2721.0, "ELITE", "ACTIVE"),
        ("elite_at_bankrupt_line", 2720.0, "ELITE", "BANKRUPT"),
        ("elite_tycoon", 1_000_000_000.0, "ELITE", "ACTIVE"),
        ("no_caste_tycoon", 10_000_000_000.0, None, "ACTIVE"),
    ]
    for account_id, cash, caste_id, expected in cases:
        create_account(account_id, "user", cash, caste_id)

        result = svc.update_player_settlement(account_id)

        assert result["status"] == expected, account_id
        assert result["achievement"] is None, account_id
        assert result["status"] not in {"WINNER", "RETIRED"}, account_id
        assert _account_status(account_id) == expected, account_id


def test_global_victory_returns_none_for_legacy_time_limit(isolated_room: str) -> None:
    svc = VictoryService()
    create_account("alpha", "user", 10_000.0, "WORKING")
    create_account("beta", "user", 20_000.0, "WORKING")
    svc.update_player_settlement("alpha")
    svc.update_player_settlement("beta")
    started_at = _elapsed_start()

    settings_list = [
        {"time_limit_seconds": 1200, "game_started_at": started_at},
        {"time_limit_seconds": 1, "game_started_at_utc": started_at},
        {
            "time_limit_seconds": 1,
            "game_started_at": started_at,
            "ultimate_owner_threshold": 1.0,
            "mass_bankruptcy_mode": True,
            "min_active_players": 1,
        },
    ]
    for settings in settings_list:
        assert svc.check_global_victory(settings) is None


def test_global_victory_returns_none_for_ultimate_owner_settings(isolated_room: str) -> None:
    svc = VictoryService()
    create_account("rich", "user", 1_600_000_000.0, "WORKING")
    svc.update_player_settlement("rich")

    settings_list = [
        {},
        {"ultimate_owner_threshold": 1_500_000_000.0},
        {"ultimate_owner_threshold": 1.0},
        {"ultimate_owner_threshold": 0.0, "mass_bankruptcy_mode": False},
    ]
    for settings in settings_list:
        assert svc.check_global_victory(settings) is None


def test_global_victory_returns_none_for_single_player(isolated_room: str) -> None:
    svc = VictoryService()
    create_account("solo", "user", 10_000_000.0, "WORKING")
    svc.update_player_settlement("solo")

    assert svc.check_global_victory(
        {
            "time_limit_seconds": 60,
            "game_started_at": _elapsed_start(),
            "ultimate_owner_threshold": 1.0,
            "mass_bankruptcy_mode": True,
            "min_active_players": 1,
        }
    ) is None
    assert svc.check_global_victory(
        {"mass_bankruptcy_mode": True, "min_active_players": 1}
    ) is None


def test_global_victory_returns_none_for_last_survivor_and_collective_bankruptcy(
    isolated_room: str,
) -> None:
    svc = VictoryService()
    create_account("last_active", "user", 4_000.0, "WORKING")
    create_account("bankrupt_a", "user", 1_000.0, "WORKING")
    create_account("bankrupt_b", "user", 0.0, "WORKING")
    _update_account("last_active", status="ACTIVE")
    _update_account("bankrupt_a", status="BANKRUPT")
    _update_account("bankrupt_b", status="BANKRUPT")
    svc.update_player_settlement("last_active")

    mass_settings = {
        "ultimate_owner_threshold": 9_999_999_999.0,
        "mass_bankruptcy_mode": True,
        "min_active_players": 1,
    }
    assert svc.check_global_victory(mass_settings) is None

    _update_account("last_active", status="BANKRUPT")
    assert svc.check_global_victory(mass_settings) is None
    assert svc.check_global_victory(
        {
            **mass_settings,
            "time_limit_seconds": 60,
            "game_started_at": _elapsed_start(),
        }
    ) is None


def test_global_victory_returns_none_with_bot_accounts(isolated_room: str) -> None:
    svc = VictoryService()
    create_account("bot:test:whale", "bot_institution", 9_000_000_000.0, None)
    create_account("human", "user", 500.0, "WORKING")
    _update_account("human", status="BANKRUPT")

    settings = {
        "time_limit_seconds": 60,
        "game_started_at": _elapsed_start(),
        "ultimate_owner_threshold": 1.0,
        "mass_bankruptcy_mode": True,
        "min_active_players": 1,
    }
    assert svc.check_global_victory(settings) is None
    assert svc.check_global_victory({"ultimate_owner_threshold": 1.0}) is None
