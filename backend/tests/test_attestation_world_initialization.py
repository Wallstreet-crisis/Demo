"""Explicit default attestation world initialisation (design 23 §1B).

Covers the formal room initialisation entry
``services.attestation_world.ensure_room_attestation_world``:

* empty base room: 0 services / 0 accounts / 0 ledger / 0 events before;
  after: 2 default services, 4 zero-balance service accounts, 2 registration
  events, 0 adapter calls, no money minted;
* creation timestamps come from the room economic clock (or an explicit
  ``now``) and are never wall-clock / back-dated;
* repeat calls, reconnects and new connections are idempotent (no duplicate
  rows or events);
* ``AttestationService()`` default construction still initialises defaults for
  write paths/fixtures, while ``RoomEngine.initialize_db`` wires the explicit
  entry after ``init_schema()``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from attestation_fixture import env  # noqa: E402

from ifrontier.infra.sqlite import schema as base_schema  # noqa: E402
from ifrontier.infra.sqlite.db import (  # noqa: E402
    close_connection,
    get_connection,
    room_id_var,
)
from ifrontier.infra.sqlite.event_store import init_event_store_schema  # noqa: E402
from ifrontier.services.attestation_services import AttestationService  # noqa: E402
from ifrontier.services.attestation_world import (  # noqa: E402
    ATTESTATION_TABLES,
    DEFAULT_WORLD_ACCOUNTS,
    ensure_room_attestation_world,
    world_status,
)

T_BEFORE = "2026-12-17T09:00:00+00:00"
T_INIT = "2026-12-17T12:00:00+00:00"
T_LATER = "2026-12-17T15:30:00+00:00"

MINIMAL_BASE_SQL = """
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
    PRIMARY KEY (account_id, symbol),
    FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS ledger_entries (
    entry_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    asset_type TEXT NOT NULL,
    symbol TEXT NOT NULL,
    delta REAL NOT NULL,
    event_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS game_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


# ---------------------------------------------------------------------------
# DB snapshot helpers
# ---------------------------------------------------------------------------


def _count(table: str) -> int:
    row = get_connection().execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
    return int(row[0])


def _count_if_exists(table: str) -> int | None:
    exists = get_connection().execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return None if exists is None else _count(table)


def _table_names() -> set[str]:
    rows = get_connection().execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {str(r["name"]) for r in rows}


def _master_snapshot() -> dict[tuple[str, str], str | None]:
    rows = get_connection().execute(
        "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()
    return {(str(r["type"]), str(r["name"])): r["sql"] for r in rows}


def _accounts() -> dict[str, dict]:
    rows = get_connection().execute(
        "SELECT account_id, owner_type, cash, status FROM accounts ORDER BY account_id"
    ).fetchall()
    return {str(r["account_id"]): dict(r) for r in rows}


def _events() -> list[dict]:
    rows = get_connection().execute(
        "SELECT event_id, event_type, occurred_at, actor_json, payload_json FROM events ORDER BY rowid"
    ).fetchall()
    out = []
    for r in rows:
        out.append(
            {
                "event_id": str(r["event_id"]),
                "event_type": str(r["event_type"]),
                "occurred_at": str(r["occurred_at"]),
                "actor": json.loads(r["actor_json"] or "{}"),
                "payload": json.loads(r["payload_json"] or "{}"),
            }
        )
    return out


def _services() -> dict[str, dict]:
    rows = get_connection().execute(
        "SELECT service_id, display_name, kind, controller_id, status, created_at, updated_at "
        "FROM attestation_services ORDER BY service_id"
    ).fetchall()
    return {str(r["service_id"]): dict(r) for r in rows}


def _new_minimal_room(env, *, name: str = "world") -> str:
    rid = f"{name}-{uuid4().hex[:10]}"
    room_id_var.set(rid)
    env.rooms.append(rid)
    conn = get_connection()
    conn.executescript(MINIMAL_BASE_SQL)
    conn.commit()
    init_event_store_schema()
    return rid


# ---------------------------------------------------------------------------
# 1. Empty room: exact world counts, zero funds, room time, idempotency
# ---------------------------------------------------------------------------


def test_world_initialisation_on_empty_room_is_zero_fund_room_timed_and_idempotent(env):
    room = _new_minimal_room(env, name="world-empty")
    env.set_time(T_BEFORE)
    assert _count_if_exists("attestation_services") is None
    assert _count_if_exists("accounts") == 0
    assert _count_if_exists("ledger_entries") == 0
    assert _count_if_exists("events") == 0
    assert _count_if_exists("attestation_adapter_calls") is None
    assert world_status()["status"] == "not_initialized"

    env.set_time(T_INIT)
    result = ensure_room_attestation_world()

    # Return contract: creation instant is the room's economic clock.
    assert result["ok"] is True and result["status"] == "initialized"
    assert result["now"] == T_INIT
    assert result["time_basis"] == "economic_clock"
    assert result["idempotent"] is False
    assert result["created"]["services"] == ["registry:default", "registry:review"]
    assert sorted(result["created"]["accounts"]) == sorted(DEFAULT_WORLD_ACCOUNTS)
    assert result["adapter_calls"] == 0
    assert result["funding"]["minted"] == 0.0 and result["funding"]["transfers"] == 0
    assert result["world"]["status"] == "initialized"
    assert result["world"]["default_agency"]["issuer"] == "registered"
    assert result["world"]["default_agency"]["reviewer"] == "registered"
    assert result["world"]["default_agency"]["issuer_registered_at"] == T_INIT
    assert result["world"]["default_agency"]["reviewer_registered_at"] == T_INIT

    # Services: exactly the two default institutions, created at the room time.
    services = _services()
    assert set(services) == {"registry:default", "registry:review"}
    assert services["registry:default"]["kind"] == "DEFAULT_NPC"
    assert services["registry:default"]["status"] == "ACTIVE"
    assert services["registry:default"]["created_at"] == T_INIT
    assert services["registry:default"]["updated_at"] == T_INIT
    assert services["registry:default"]["controller_id"] == "registry:default"
    assert services["registry:review"]["kind"] == "DEFAULT_REVIEWER"
    assert services["registry:review"]["status"] == "ACTIVE"
    assert services["registry:review"]["created_at"] == T_INIT
    assert services["registry:review"]["updated_at"] == T_INIT
    assert services["registry:review"]["controller_id"] == "registry:review"

    # Four zero-balance service accounts: no money is minted or seeded.
    accounts = _accounts()
    assert set(accounts) == set(DEFAULT_WORLD_ACCOUNTS)
    for account_id, row in accounts.items():
        assert row["owner_type"] == "service"
        assert float(row["cash"]) == 0.0, account_id
        assert row["status"] == "ACTIVE"
    assert sum(float(row["cash"]) for row in accounts.values()) == 0.0
    assert _count("ledger_entries") == 0
    assert _count("positions") == 0
    assert result["default_account_balances"] == {a: 0.0 for a in DEFAULT_WORLD_ACCOUNTS}

    # Exactly two service-registration events at the same instant, no adapter.
    events = _events()
    assert len(events) == 2
    assert {e["event_type"] for e in events} == {"attestation.service_registered"}
    assert {e["occurred_at"] for e in events} == {T_INIT}
    assert {e["payload"]["service_id"] for e in events} == {"registry:default", "registry:review"}
    assert {e["actor"]["user_id"] for e in events} == {"registry:default", "registry:review"}
    assert _count("attestation_adapter_calls") == 0
    assert all(table in _table_names() for table in ATTESTATION_TABLES)

    # --- repeat call (later clock): no duplicate rows/events/world rewrite --
    counts_after_first = {
        "services": _count("attestation_services"),
        "accounts": _count("accounts"),
        "events": _count("events"),
        "ledger": _count("ledger_entries"),
        "adapter": _count("attestation_adapter_calls"),
    }
    assert counts_after_first == {
        "services": 2,
        "accounts": 4,
        "events": 2,
        "ledger": 0,
        "adapter": 0,
    }
    env.set_time(T_LATER)
    repeated = ensure_room_attestation_world()
    assert repeated["now"] == T_LATER
    assert repeated["time_basis"] == "economic_clock"
    assert repeated["idempotent"] is True
    assert repeated["created"] == {"services": [], "accounts": []}
    assert {
        "services": _count("attestation_services"),
        "accounts": _count("accounts"),
        "events": _count("events"),
        "ledger": _count("ledger_entries"),
        "adapter": _count("attestation_adapter_calls"),
    } == counts_after_first
    # The first registration instant is preserved (no re-registration/backfill).
    services_again = _services()
    assert services_again["registry:default"]["created_at"] == T_INIT
    assert services_again["registry:review"]["created_at"] == T_INIT
    assert {e["occurred_at"] for e in _events()} == {T_INIT}
    assert {a: float(r["cash"]) for a, r in _accounts().items()} == {
        a: 0.0 for a in DEFAULT_WORLD_ACCOUNTS
    }

    # --- reconnect / restart on a fresh connection -------------------------
    snapshot_before_restart = _master_snapshot()
    close_connection(room)
    room_id_var.set(room)
    restarted = ensure_room_attestation_world()
    assert restarted["idempotent"] is True
    assert restarted["created"] == {"services": [], "accounts": []}
    assert {
        "services": _count("attestation_services"),
        "accounts": _count("accounts"),
        "events": _count("events"),
        "ledger": _count("ledger_entries"),
        "adapter": _count("attestation_adapter_calls"),
    } == counts_after_first
    assert {s["created_at"] for s in _services().values()} == {T_INIT}
    assert {e["occurred_at"] for e in _events()} == {T_INIT}
    assert _master_snapshot() == snapshot_before_restart
    assert world_status()["status"] == "initialized"


# ---------------------------------------------------------------------------
# 2. Explicit now + pre-existing funds: verbatim time, no mint/change
# ---------------------------------------------------------------------------


def test_explicit_now_is_used_verbatim_and_existing_funds_are_untouched(env):
    room = _new_minimal_room(env, name="world-explicit")
    conn = get_connection()
    conn.execute(
        "INSERT INTO accounts(account_id, owner_type, cash) VALUES (?, ?, ?)",
        ("user:alice", "user", 777.0),
    )
    conn.commit()
    assert _accounts() == {
        "user:alice": {"account_id": "user:alice", "owner_type": "user", "cash": 777.0, "status": "ACTIVE"}
    }
    assert _count("ledger_entries") == 0

    # Room clock is earlier than the explicit instant: the explicit now wins
    # and the room clock is never silently substituted.
    env.set_time(T_BEFORE)
    result = ensure_room_attestation_world(now=T_LATER)
    assert result["now"] == T_LATER and result["time_basis"] == "explicit"
    assert result["idempotent"] is False
    services = _services()
    assert {s["created_at"] for s in services.values()} == {T_LATER}
    assert {e["occurred_at"] for e in _events()} == {T_LATER}
    accounts = _accounts()
    assert set(accounts) == {"user:alice"} | set(DEFAULT_WORLD_ACCOUNTS)
    assert float(accounts["user:alice"]["cash"]) == 777.0  # pre-existing funds untouched
    for account_id in DEFAULT_WORLD_ACCOUNTS:
        assert float(accounts[account_id]["cash"]) == 0.0
    assert sum(float(r["cash"]) for r in accounts.values()) == 777.0  # no minting
    assert _count("ledger_entries") == 0
    assert _count("attestation_adapter_calls") == 0

    # A later repeat with the room clock is idempotent and keeps T_LATER.
    env.set_time(T_BEFORE)
    again = ensure_room_attestation_world()
    assert again["idempotent"] is True
    assert {s["created_at"] for s in _services().values()} == {T_LATER}
    assert {e["occurred_at"] for e in _events()} == {T_LATER}
    assert _count("accounts") == 5 and _count("events") == 2

    # Invalid explicit time fails before any world write.
    blank = _new_minimal_room(env, name="world-invalid-now")
    with pytest.raises(ValueError):
        ensure_room_attestation_world(now="not-a-timestamp")
    assert _count_if_exists("attestation_services") is None
    assert _count("accounts") == 0 and _count("events") == 0
    assert _count_if_exists("attestation_adapter_calls") is None


# ---------------------------------------------------------------------------
# 3. Compatibility: AttestationService() default still seeds the world
# ---------------------------------------------------------------------------


def test_attestation_service_default_constructor_still_initialises_world(env):
    room = _new_minimal_room(env, name="world-default-ctor")
    env.set_time(T_INIT)
    svc = AttestationService()
    assert _count("attestation_services") == 2
    assert _count("accounts") == 4
    assert _count("events") == 2
    assert _count("ledger_entries") == 0
    assert {s["created_at"] for s in _services().values()} == {T_INIT}
    for row in _accounts().values():
        assert float(row["cash"]) == 0.0
    assert svc.list_services() and len(svc.list_services()) == 2

    # A second default construction is idempotent as well.
    AttestationService()
    assert _count("attestation_services") == 2
    assert _count("accounts") == 4
    assert _count("events") == 2
    assert _count("attestation_adapter_calls") == 0
    assert svc.adapter_call_count() == 0


# ---------------------------------------------------------------------------
# 4. Realistic new-room sequence: init_schema then explicit world init
# ---------------------------------------------------------------------------


def test_room_bootstrap_init_schema_then_explicit_world_init_preserves_seeded_funds(env):
    room = env.new_room(name="world-bootstrap", seed=False)
    # RoomEngine.initialize_db calls init_schema() first: base schema and
    # pre-created module tables, but no default world is registered by schema.
    assert _count_if_exists("attestation_services") == 0
    assert _count_if_exists("news_evidence_packs") == 0
    assert _count("attestation_adapter_calls") == 0
    before_accounts = _accounts()
    before_events = _count("events")
    before_master = _master_snapshot()
    assert before_accounts  # base initialisation seeds bot accounts
    cash_before = sum(float(r["cash"]) for r in before_accounts.values())
    env.set_time(T_INIT)

    result = ensure_room_attestation_world(now=T_INIT)
    assert result["now"] == T_INIT and result["status"] == "initialized"
    accounts_after = _accounts()
    assert set(accounts_after) == set(before_accounts) | set(DEFAULT_WORLD_ACCOUNTS)
    for account_id in DEFAULT_WORLD_ACCOUNTS:
        assert float(accounts_after[account_id]["cash"]) == 0.0
    # Every pre-existing seeded account keeps its exact balance: world init
    # neither mints nor diverts funds.
    for account_id, row in before_accounts.items():
        assert float(accounts_after[account_id]["cash"]) == float(row["cash"])
    assert sum(float(r["cash"]) for r in accounts_after.values()) == cash_before
    assert _count("ledger_entries") == 0
    assert _count("events") == before_events + 2
    assert _count("attestation_services") == 2
    assert _count("attestation_adapter_calls") == 0
    assert {s["created_at"] for s in _services().values()} == {T_INIT}
    new_events = [e for e in _events() if e["event_type"] == "attestation.service_registered"]
    assert {e["occurred_at"] for e in new_events} == {T_INIT}
    # World init added rows only; schema came from init_schema.
    assert _master_snapshot() == before_master

    # Re-running the room bootstrap world step is idempotent.
    again = ensure_room_attestation_world(now=T_INIT)
    assert again["idempotent"] is True
    assert _count("attestation_services") == 2
    assert _count("accounts") == len(accounts_after)
    assert _count("events") == before_events + 2
    assert _count("attestation_adapter_calls") == 0


def test_world_status_reports_schema_ready_before_default_registration(env):
    room = env.new_room(name="world-status", seed=False)
    # New-room schema is pre-created by init_schema, default world not yet.
    status = world_status()
    assert status["schema_ready"] is True
    assert status["world_initialized"] is False
    assert status["status"] == "schema_ready"
    assert status["default_agency"]["issuer"] == "absent"
    assert status["default_agency"]["reviewer"] == "absent"
    assert status["missing_tables"] == []

    env.set_time(T_INIT)
    result = ensure_room_attestation_world()
    assert result["before"]["status"] == "schema_ready"
    assert result["world"]["status"] == "initialized"
    assert result["world"]["world_initialized"] is True


def test_old_room_with_base_schema_only_can_be_migrated_explicitly(env):
    """An old room (no module tables, e.g. pre-attestation DB) migrates via init_schema."""
    room = env.new_room(name="world-old-room", seed=False)
    # Simulate a legacy room: drop the attestation/news-evidence tables that a
    # modern init_schema() would have created.  Base tables and data stay.
    conn = get_connection()
    for table in ATTESTATION_TABLES + (
        "news_evidence_packs",
        "news_evidence_items",
        "news_evidence_declarations",
        "news_evidence_disclosures",
        "news_evidence_contract_bindings",
        "news_evidence_case_submissions",
    ):
        conn.execute(f'DROP TABLE IF EXISTS "{table}"')
    conn.commit()
    close_connection(room)
    room_id_var.set(room)
    assert world_status()["status"] == "not_initialized"
    accounts_before = _accounts()
    events_before = _count("events")
    env.set_time(T_INIT)

    # Explicit migration: old-room bootstrap calls init_schema() then the
    # explicit world initialisation.  schema init creates tables, no world.
    base_schema.init_schema()
    assert _count("attestation_services") == 0
    assert _count("attestation_adapter_calls") == 0
    assert _accounts() == accounts_before  # init_schema is idempotent on data
    assert _count("events") == events_before
    status = world_status()
    assert status["status"] == "schema_ready" and status["schema_ready"] is True

    result = ensure_room_attestation_world(now=T_INIT)
    assert result["status"] == "initialized"
    accounts_after = _accounts()
    assert set(accounts_after) == set(accounts_before) | set(DEFAULT_WORLD_ACCOUNTS)
    for account_id in DEFAULT_WORLD_ACCOUNTS:
        assert float(accounts_after[account_id]["cash"]) == 0.0
    for account_id, row in accounts_before.items():
        assert float(accounts_after[account_id]["cash"]) == float(row["cash"])
    assert _count("attestation_services") == 2
    assert _count("events") == events_before + 2
    assert _count("news_evidence_packs") == 0
    assert _count("attestation_adapter_calls") == 0
    assert {s["created_at"] for s in _services().values()} == {T_INIT}
