from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.infra.sqlite import companies, db
from ifrontier.infra.sqlite.companies import current_company, init_company_schema, record_state
from ifrontier.infra.sqlite.securities import get_security, set_status, upsert_security
from ifrontier.services.scenario_rules import evaluate_scenario_card

NOW = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)


def _init_db() -> None:
    conn = db.get_connection()
    with conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS securities (
                symbol TEXT PRIMARY KEY,
                sector TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'TRADABLE',
                seed_price REAL NOT NULL DEFAULT 1.0
            )
        """)
        conn.execute(
            "INSERT OR IGNORE INTO securities(symbol, sector, status, seed_price) "
            "VALUES ('AAA', 'TECH', 'TRADABLE', 10.0)"
        )
    init_company_schema()


def _count_history(symbol: str = "AAA") -> int:
    row = db.get_connection().execute(
        "SELECT COUNT(*) AS n FROM company_history WHERE symbol = ?", (symbol,)
    ).fetchone()
    return int(row["n"])


def _call(symbol: str, state: str, event_id: str, reason: str = "test event", now: datetime = NOW) -> bool:
    return record_state(symbol=symbol, state=state, event_id=event_id, reason=reason, now=now)


def _card(world: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        success_criteria={"world_v1": world or {}},
        activation_prob=1.0,
        failure_outcome=None,
        parent_card_id=None,
    )


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    room = f"company-{uuid4().hex[:8]}"
    monkeypatch.setattr(db, "_get_db_path", lambda room_id: tmp_path / f"{room_id}.db")
    token = db.room_id_var.set(room)
    try:
        _init_db()
        yield room
    finally:
        db.close_connection(room)
        db.room_id_var.reset(token)


def test_company_state_and_trading_halt_are_independent(isolated_db):
    # Trading halt alone must not invent a distressed company.
    upsert_security(symbol="AAA", sector="TECH", status="HALTED", seed_price=10.0)
    assert get_security("AAA").status == "HALTED"
    assert current_company("AAA")["state"] == "OPERATING"
    assert _count_history() == 1

    # A distressed/defaulted company remains tradable until an explicit halt/exit.
    upsert_security(symbol="AAA", sector="TECH", status="TRADABLE", seed_price=10.0)
    assert _call("AAA", "DISTRESSED", "evt-distress") is True
    assert current_company("AAA")["state"] == "DISTRESSED"
    assert get_security("AAA").status == "TRADABLE"

    assert _call("AAA", "DEFAULTED", "evt-default") is True
    assert current_company("AAA")["state"] == "DEFAULTED"
    assert get_security("AAA").status == "TRADABLE"


def test_exited_cannot_be_reopened_and_persists_halt(isolated_db):
    assert _call("AAA", "EXITED", "evt-exit") is True
    assert current_company("AAA")["state"] == "EXITED"
    assert get_security("AAA").status == "HALTED"

    # Retrying the same exit event is idempotent, not an error.
    assert _call("AAA", "EXITED", "evt-exit") is False
    assert _count_history() == 2

    # A brand-new event cannot reopen or move an exited issuer.
    with pytest.raises(ValueError):
        _call("AAA", "OPERATING", "evt-reopen-1")
    with pytest.raises(ValueError):
        _call("AAA", "RESTRUCTURING", "evt-reopen-2")

    # Pool reloads / legacy edits also cannot flip the trading status back.
    upsert_security(symbol="AAA", sector="TECH", status="TRADABLE", seed_price=10.0)
    assert get_security("AAA").status == "HALTED"
    conn = db.get_connection()
    with conn:
        conn.execute("UPDATE securities SET status='TRADABLE' WHERE symbol='AAA'")
    assert get_security("AAA").status == "HALTED"
    assert current_company("AAA")["state"] == "EXITED"


def test_state_survives_restart_and_protections_remain(isolated_db):
    room = isolated_db
    assert _call("AAA", "LIQUIDATING", "evt-liq") is True
    assert _call("AAA", "EXITED", "evt-exit-restart") is True

    db.close_connection(room)

    # Reconnect to the same on-disk room database.
    assert current_company("AAA")["state"] == "EXITED"
    assert get_security("AAA").status == "HALTED"
    assert _count_history() == 3

    # Idempotency and exit protection survive the reopen.
    assert _call("AAA", "EXITED", "evt-exit-restart") is False
    with pytest.raises(ValueError):
        _call("AAA", "OPERATING", "evt-after-restart")
    upsert_security(symbol="AAA", sector="TECH", status="TRADABLE", seed_price=10.0)
    assert get_security("AAA").status == "HALTED"


def test_retry_is_idempotent(isolated_db):
    assert _call(" aaa ", "RESTRUCTURING", "evt-same", reason="plan") is True
    seq_before = current_company("AAA")["seq"]

    assert _call("AAA", "RESTRUCTURING", "evt-same", reason="plan") is False
    company = current_company("AAA")
    assert company["state"] == "RESTRUCTURING"
    assert company["seq"] == seq_before
    assert _count_history() == 2


def test_exited_issuer_status_update_raises_instead_of_silent_correction(isolated_db):
    assert _call("AAA", "EXITED", "evt-exit-status") is True

    with pytest.raises(ValueError):
        set_status(symbol="AAA", status="TRADABLE")

    assert get_security("AAA").status == "HALTED"
    assert current_company("AAA")["state"] == "EXITED"


def test_conflicting_events_are_rejected(isolated_db):
    assert _call("AAA", "DISTRESSED", "evt-conflict", reason="first") is True

    # Same event id with a different payload must fail, not append history.
    with pytest.raises(ValueError):
        _call("AAA", "DEFAULTED", "evt-conflict", reason="first")
    with pytest.raises(ValueError):
        _call("AAA", "DISTRESSED", "evt-conflict", reason="changed")
    assert current_company("AAA")["state"] == "DISTRESSED"
    assert _count_history() == 2

    # Unknown issuer and malformed events are rejected.
    with pytest.raises(ValueError):
        _call("UNKNOWN", "OPERATING", "evt-unknown")
    with pytest.raises(ValueError):
        record_state(symbol="AAA", state="NOT_A_STATE", event_id="evt-bad-state", reason="r", now=NOW)
    with pytest.raises(ValueError):
        record_state(
            symbol="AAA",
            state="DISTRESSED",
            event_id="evt-naive",
            reason="r",
            now=datetime(2026, 1, 2, 12, 0),
        )
    with pytest.raises(ValueError):
        record_state(symbol="AAA", state="DISTRESSED", event_id="  ", reason="r", now=NOW)
    assert current_company("AAA")["state"] == "DISTRESSED"
    assert _count_history() == 2


def test_scenario_company_state_condition(isolated_db):
    ok = evaluate_scenario_card(
        _card({"company_state": {"symbol": "AAA", "state": "OPERATING"}}), now=NOW
    )
    assert ok.action == "success"

    assert _call("AAA", "DISTRESSED", "evt-distress-scenario") is True
    stale = evaluate_scenario_card(
        _card({"company_state": {"symbol": "AAA", "state": "OPERATING"}}), now=NOW
    )
    assert stale.action == "failure"
    assert stale.reason == "COMPANY_STATE_MISMATCH"

    matched = evaluate_scenario_card(
        _card({"company_state": {"symbol": "aaa", "state": "DISTRESSED"}}), now=NOW
    )
    assert matched.action == "success"

    missing = evaluate_scenario_card(
        _card({"company_state": {"symbol": "UNKNOWN", "state": "OPERATING"}}), now=NOW
    )
    assert missing.action == "failure"
    assert missing.reason == "COMPANY_STATE_MISMATCH"

    invalid = evaluate_scenario_card(
        _card({"company_state": {"symbol": "AAA", "state": "BOGUS"}}), now=NOW
    )
    assert invalid.action == "failure"
    assert invalid.reason == "CONDITION_ERROR"


def test_scenario_active_symbol_is_independent_of_company_state(isolated_db):
    # Distressed but still tradable: both conditions evaluate independently.
    assert _call("AAA", "DISTRESSED", "evt-independent") is True
    both = evaluate_scenario_card(
        _card({
            "company_state": {"symbol": "AAA", "state": "DISTRESSED"},
            "active_symbol": "AAA",
        }),
        now=NOW,
    )
    assert both.action == "success"

    # Halted while company stays operating: state passes, trading fails.
    upsert_security(symbol="AAA", sector="TECH", status="HALTED", seed_price=10.0)
    assert current_company("AAA")["state"] == "DISTRESSED"
    state_only = evaluate_scenario_card(
        _card({"company_state": {"symbol": "AAA", "state": "DISTRESSED"}}), now=NOW
    )
    assert state_only.action == "success"
    active_only = evaluate_scenario_card(_card({"active_symbol": "AAA"}), now=NOW)
    assert active_only.action == "failure"
    assert active_only.reason == "ACTIVE_SYMBOL_NOT_TRADABLE"

    # Exit halts trading but active_symbol only depends on tradability, not state.
    upsert_security(symbol="AAA", sector="TECH", status="TRADABLE", seed_price=10.0)
    assert _call("AAA", "EXITED", "evt-exit-active") is True
    exited = evaluate_scenario_card(_card({"active_symbol": "AAA"}), now=NOW)
    assert exited.action == "failure"
    assert exited.reason == "ACTIVE_SYMBOL_NOT_TRADABLE"
    missing = evaluate_scenario_card(_card({"active_symbol": "UNKNOWN"}), now=NOW)
    assert missing.action == "failure"
    assert missing.reason == "ACTIVE_SYMBOL_NOT_TRADABLE"
    invalid = evaluate_scenario_card(_card({"active_symbol": "   "}), now=NOW)
    assert invalid.action == "failure"
    assert invalid.reason == "CONDITION_ERROR"
