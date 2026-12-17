"""Shared fixtures/helpers for the counterfactual acceptance tests.

Not collected by pytest (name does not start with ``test_``).  Both
``test_economic_counterfactual.py`` (core outcomes/permissions) and
``test_economic_counterfactual_boundaries.py`` (isolation/time/old evidence/
refusals) import from here so the shared room fixture, fingerprint and
semantic-comparison helpers stay in one place.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import room_meta
from ifrontier.infra.sqlite import db as db_module
from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.services.contracts import ContractService
from ifrontier.services.economic_explain import (
    explain_contract_execution,
    simulate_contract_rule_choice,
)


T0 = "2026-12-16T09:00:00+00:00"
T1 = "2026-12-16T10:00:00+00:00"
T2 = "2026-12-16T11:00:00+00:00"
ALL_OR_NOTHING = {"params": {"min_fill_ratio": 1.0}}
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
HYP_RE = re.compile(r"hyp-[a-z-]+-\d+")

# Keys that only carry simulation-local rowids / wall-clock reads.  They are
# excluded when comparing a hypothetical explanation with a real one.
_DROP_KEYS = {
    "event_id",
    "entry_id",
    "ledger_entry_ids",
    "settlement_event_id",
    "execution_event_id",
    "right_event_id",
    "commit_order",
    "ledger_order",
    "from_ledger_order",
    "to_ledger_order",
    "recorded_at",
    "ledger_recorded_at_min",
    "from_entry_id",
    "to_entry_id",
    "correlation_id",
    "causation_id",
    "event_ref",
}

class _Env:
    def __init__(self, monkeypatch, base: Path, cf_tmp: Path):
        self.monkeypatch = monkeypatch
        self.base = base
        self.cf_tmp = cf_tmp
        self.rooms: list[str] = []

    def new_room(self) -> str:
        rid = f"cf-{uuid4().hex[:12]}"
        room_id_var.set(rid)
        init_schema()
        self.rooms.append(rid)
        return rid

    def set_time(self, iso: str) -> None:
        self.monkeypatch.setenv("IF_GAME_NOW_UTC", iso)

    @contextmanager
    def use(self, room: str):
        token = room_id_var.set(room)
        try:
            yield
        finally:
            room_id_var.reset(token)

@pytest.fixture
def env(tmp_path, monkeypatch):
    base = tmp_path / "rooms"
    base.mkdir(parents=True, exist_ok=True)
    cf_tmp = tmp_path / "cf-tmp"
    cf_tmp.mkdir(parents=True, exist_ok=True)

    def _db_path(rid: str) -> Path:
        room_dir = base / rid
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    monkeypatch.setattr(db_module, "_get_db_path", _db_path)
    monkeypatch.setattr(room_meta, "get_room_meta_path", lambda rid: base / f"{rid}-meta.json")
    monkeypatch.setattr(room_meta, "get_rooms_dir", lambda: base)
    monkeypatch.setattr(room_meta, "get_legacy_db_path", lambda: base / "legacy.db")
    # Keep every temp snapshot inside this test's tmp_path so cleanup can be
    # asserted deterministically.
    monkeypatch.setattr(tempfile, "tempdir", str(cf_tmp))
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "false")
    monkeypatch.setenv("IF_GAME_NOW_UTC", T0)
    for key in (
        "IF_GAME_EPOCH_UTC",
        "IF_SECONDS_PER_GAME_DAY",
        "IF_GAME_TIME_SPEED_MULTIPLIER",
        "IF_TRADING_RATIO",
        "IF_CLOSING_BUFFER_RATIO",
        "IF_HOLIDAY_EVERY_DAYS",
        "IF_HOLIDAY_LENGTH_DAYS",
        "IF_GAME_TIME_PAUSED",
        "IF_GAME_CLOCK_ANCHOR_REAL_UTC",
        "IF_GAME_CLOCK_ANCHOR_LOGICAL_UTC",
        "IF_GAME_CLOCK_ANCHOR_SPEED_MULTIPLIER",
        "IF_COUNTERFACTUAL_MAX_SNAPSHOT_BYTES",
    ):
        monkeypatch.delenv(key, raising=False)
    state = _Env(monkeypatch, base, cf_tmp)
    try:
        yield state
    finally:
        for rid in state.rooms:
            close_connection(rid)
        room_id_var.set("default")

def _service() -> ContractService:
    return ContractService(SqliteEventStore())

def _seed(account_id: str, cash: float = 0.0) -> None:
    create_account(account_id, owner_type="user", initial_cash=float(cash))

def _transfer(from_account: str, to_account: str, quantity, *, asset_type="CASH", symbol="CASH"):
    return {
        "from": from_account,
        "to": to_account,
        "asset_type": asset_type,
        "symbol": symbol,
        "quantity": quantity,
    }

def _rule(rule_id: str, transfers, *, condition=True, schedule=None):
    return {
        "rule_id": rule_id,
        "schedule": schedule or {"type": "once"},
        "condition": condition,
        "actions": {"transfers": transfers},
    }

def _create(
    service: ContractService,
    *,
    title: str,
    parties,
    rules=None,
    transfers=None,
    required_signers=None,
    creator=None,
    signers=None,
    default_policy=None,
    trigger_policy=None,
    kind: str = "RULES",
    activate: bool = True,
    activate_actor=None,
) -> str:
    terms: dict = {}
    if rules is not None:
        terms["rules"] = rules
    if transfers is not None:
        terms["transfers"] = transfers
    if default_policy is not None:
        terms["default_policy"] = default_policy
    parties = list(parties)
    required = list(required_signers) if required_signers is not None else list(parties)
    actor = creator or parties[0]
    contract_id = service.create_contract(
        kind=kind,
        title=title,
        terms=terms,
        parties=parties,
        required_signers=required,
        actor_id=actor,
        trigger_policy=trigger_policy,
    )
    for signer in signers if signers is not None else required:
        service.sign_contract(contract_id=contract_id, signer=signer)
    if activate:
        service.activate_contract(contract_id=contract_id, actor_id=activate_actor or actor)
    return contract_id

def _fingerprint() -> dict:
    """Content hash over every SQLite table plus schema (formal mutation detector)."""

    conn = get_connection()
    tables = [
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        if not str(row[0]).startswith("sqlite_")
    ]
    digest = hashlib.sha256()
    counts: dict[str, int] = {}
    for table in tables:
        try:
            rows = conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
        except sqlite3.OperationalError:
            rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
        counts[table] = len(rows)
        digest.update(table.encode("utf-8"))
        for row in rows:
            digest.update(
                json.dumps(list(row), ensure_ascii=False, default=str, sort_keys=True).encode(
                    "utf-8"
                )
            )
    return {"tables": counts, "sha256": digest.hexdigest()}

def _blob(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)

def _normalise_ids(value):
    if isinstance(value, dict):
        return {
            key: _normalise_ids(item)
            for key, item in value.items()
            if key not in _DROP_KEYS
        }
    if isinstance(value, list):
        return [_normalise_ids(item) for item in value]
    if isinstance(value, str):
        return UUID_RE.sub("<id>", HYP_RE.sub("<id>", value))
    return value

def _semantic_explanation(explanation: dict) -> dict:
    """Comparable view of a hypothetical vs a real execution explanation."""

    view = _normalise_ids(explanation)
    # ``as_of`` is the caller's knowledge cutoff; the real helper calls above do
    # not pass one, so it is not part of the execution evidence being compared.
    for key in ("summary", "explanation", "counterfactual_context", "as_of"):
        view.pop(key, None)
    timing = view.get("timing")
    if isinstance(timing, dict):
        timing.pop("as_of", None)
    settlement = view.get("settlement")
    if isinstance(settlement, dict):
        settlement.pop("status_source", None)
    return view

def _event_rows(contract_id: str, type_part: str | None = None) -> list[dict]:
    rows = get_connection().execute(
        "SELECT event_id, event_type, payload_json, actor_user_id FROM events "
        "WHERE contract_id = ? ORDER BY rowid ASC",
        (contract_id,),
    ).fetchall()
    out = []
    for row in rows:
        if type_part is not None and type_part not in str(row["event_type"]).lower():
            continue
        out.append(
            {
                "event_id": str(row["event_id"]),
                "event_type": str(row["event_type"]),
                "payload": json.loads(row["payload_json"] or "{}"),
                "actor": row["actor_user_id"],
            }
        )
    return out

def _ledger_rows(event_id: str | None = None) -> list[dict]:
    conn = get_connection()
    if event_id is None:
        rows = conn.execute(
            "SELECT account_id, asset_type, symbol, delta, event_id FROM ledger_entries ORDER BY rowid"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT account_id, asset_type, symbol, delta, event_id FROM ledger_entries "
            "WHERE event_id = ? ORDER BY rowid",
            (event_id,),
        ).fetchall()
    return [dict(row) for row in rows]

def _real_rule_explanation(contract_id: str, observer: str, rule_id: str) -> dict:
    rows = [
        row
        for row in _event_rows(contract_id, "rule_executed")
        if str(row["payload"].get("rule_id") or "") == rule_id
    ]
    assert rows, "expected a real rule receipt"
    return explain_contract_execution(
        contract_id, observer=observer, execution_event_id=rows[-1]["event_id"]
    )

def _real_settle_explanation(contract_id: str, observer: str) -> dict:
    settled = _event_rows(contract_id, "settled")
    assert settled, "expected a real settled receipt"
    sid = settled[-1]["payload"].get("settlement_event_id")
    return explain_contract_execution(contract_id, observer=observer, settlement_event_id=sid)

def _assert_no_temp_left(env: _Env) -> None:
    leftovers = list(env.cf_tmp.iterdir())
    assert leftovers == [], f"counterfactual temp files were not cleaned up: {leftovers}"

def _assert_clean_formal_state(env: _Env, before_fp: dict, contract_id: str, *, cash: dict) -> None:
    assert _fingerprint() == before_fp
    for account, amount in cash.items():
        assert get_snapshot(account).cash == pytest.approx(amount)
    assert get_contract_record(contract_id).status == "ACTIVE"
    assert _event_rows(contract_id, "rule_executed") == []
    contract_event_ids = {row["event_id"] for row in _event_rows(contract_id)}
    assert all(row["event_id"] not in contract_event_ids for row in _ledger_rows())
    _assert_no_temp_left(env)

def _two_worlds_payee_view(env, *, payer_cash: float):
    room = env.new_room()
    env.set_time(T0)
    _seed("user:payer", payer_cash)
    _seed("user:payee", 0.0)
    _seed("user:other", 0.0)
    service = _service()
    condition = {"op": ">=", "left": {"var": "cash:user:payer"}, "right": 5000}
    # Quantity reads the payer's private cash; the amount paid is still 3000 in
    # both worlds as long as the payer is above 3000.
    quantity = {"expr": {"op": "min", "args": [3000, {"var": "cash:user:payer"}]}}
    cid = _create(
        service,
        title="private reading world",
        parties=["user:payer", "user:payee", "user:other"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        rules=[_rule("r_expr", [_transfer("user:payer", "user:payee", quantity)], condition=condition)],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    before_fp = _fingerprint()
    payee = simulate_contract_rule_choice(cid, observer="user:payee", actor_id="user:payer")
    payer = simulate_contract_rule_choice(cid, observer="user:payer", actor_id="user:payer")
    assert _fingerprint() == before_fp
    _assert_no_temp_left(env)
    return {
        "room": room,
        "cid": cid,
        "payee": payee,
        "payer": payer,
        "before_fp": before_fp,
    }
