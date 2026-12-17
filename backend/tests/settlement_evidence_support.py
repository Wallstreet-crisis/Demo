"""Shared helpers for P2 settlement evidence / version binding tests.

Not a pytest test module (no ``test_`` prefix): both
``test_settlement_evidence_parity.py`` and
``test_settlement_evidence_boundaries.py`` import these helpers and the ``env``
fixture from here so the two test files stay readable.

Every helper uses the real isolated SQLite room, real ``ContractService`` and
real ledger/rights services; no model, network or default database is used.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.infra.sqlite import db as db_module
from ifrontier.infra.sqlite.contracts import get_contract as get_contract_row
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.services import rights as rights_service
from ifrontier.services.contracts import ContractService


T0 = "2026-12-16T09:00:00+00:00"
T1 = "2026-12-16T10:00:00+00:00"
T2 = "2026-12-16T11:00:00+00:00"
NOW = datetime(2026, 12, 16, 9, 0, 0, tzinfo=timezone.utc)
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

_STATE_TABLES = (
    "accounts",
    "positions",
    "ledger_entries",
    "contracts",
    "events",
    "rights",
    "right_events",
    "game_meta",
)


# ---------------------------------------------------------------------------
# Isolated room fixture
# ---------------------------------------------------------------------------


class _Env:
    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.rooms = []

    def new_room(self) -> str:
        rid = f"settlement-evidence-{uuid4().hex[:12]}"
        room_id_var.set(rid)
        init_schema()
        self.rooms.append(rid)
        return rid

    def set_time(self, iso: str) -> None:
        self.monkeypatch.setenv("IF_GAME_NOW_UTC", iso)


@pytest.fixture
def env(tmp_path, monkeypatch):
    base = tmp_path / "settlement-evidence-rooms"

    def _db_path(rid: str) -> Path:
        room_dir = base / rid
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    monkeypatch.setattr(db_module, "_get_db_path", _db_path)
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
    ):
        monkeypatch.delenv(key, raising=False)
    state = _Env(monkeypatch)
    try:
        yield state
    finally:
        for rid in state.rooms:
            close_connection(rid)
        room_id_var.set("default")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _service(store: SqliteEventStore | None = None) -> ContractService:
    return ContractService(store if store is not None else SqliteEventStore())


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


def _sha_terms(terms) -> str:
    canonical = json.dumps(terms, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _create_contract(
    service: ContractService,
    *,
    terms,
    parties,
    required_signers,
    creator: str,
    kind: str = "RULES",
    signers=None,
    activate: bool = True,
) -> str:
    cid = service.create_contract(
        kind=kind,
        title="settlement evidence contract",
        terms=terms,
        parties=list(parties),
        required_signers=list(required_signers),
        actor_id=creator,
    )
    for signer in signers if signers is not None else required_signers:
        service.sign_contract(contract_id=cid, signer=signer)
    if activate:
        service.activate_contract(contract_id=cid, actor_id=creator)
    return cid


def _manual_contract(
    service: ContractService,
    *,
    transfers,
    parties,
    required_signers,
    creator: str,
    default_policy=None,
) -> str:
    terms = {"transfers": list(transfers)}
    if default_policy is not None:
        terms["default_policy"] = default_policy
    return _create_contract(
        service,
        terms=terms,
        parties=parties,
        required_signers=required_signers,
        creator=creator,
        kind="CUSTOM",
    )


def _rule_contract(
    service: ContractService,
    *,
    rules,
    parties,
    required_signers,
    creator: str,
    default_policy=None,
    activate: bool = True,
) -> str:
    terms = {"rules": list(rules)}
    if default_policy is not None:
        terms["default_policy"] = default_policy
    return _create_contract(
        service,
        terms=terms,
        parties=parties,
        required_signers=required_signers,
        creator=creator,
        activate=activate,
    )


def _events(contract_id: str) -> list[dict]:
    rows = get_connection().execute(
        "SELECT event_id, event_type, payload_json FROM events WHERE contract_id = ? ORDER BY rowid",
        (contract_id,),
    ).fetchall()
    return [
        {
            "event_id": str(row["event_id"]),
            "event_type": str(row["event_type"]),
            "payload": json.loads(row["payload_json"] or "{}"),
        }
        for row in rows
    ]


def _events_like(contract_id: str, part: str) -> list[dict]:
    return [event for event in _events(contract_id) if part in event["event_type"].lower()]


def _rule_events(contract_id: str) -> list[dict]:
    return _events_like(contract_id, "rule_executed")


def _settled_events(contract_id: str) -> list[dict]:
    return _events_like(contract_id, "settled")


def _defaulted_events(contract_id: str) -> list[dict]:
    return _events_like(contract_id, "defaulted")


def _ledger_rows(event_id: str | None = None) -> list[dict]:
    conn = get_connection()
    if event_id is None:
        rows = conn.execute(
            "SELECT account_id, asset_type, symbol, delta, event_id FROM ledger_entries ORDER BY rowid"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT account_id, asset_type, symbol, delta, event_id FROM ledger_entries WHERE event_id = ? ORDER BY rowid",
            (str(event_id),),
        ).fetchall()
    return [dict(row) for row in rows]


def _cash(account_id: str) -> float:
    return float(get_snapshot(account_id).cash)


def _right_row(credential_id: str) -> dict:
    row = get_connection().execute(
        "SELECT holder_id, status, version FROM rights WHERE credential_id = ?",
        (str(credential_id),),
    ).fetchone()
    assert row is not None
    return dict(row)


def _fingerprint() -> dict:
    conn = get_connection()
    return {
        "counts": {
            table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in _STATE_TABLES
        },
        "cash": {
            str(row["account_id"]): round(float(row["cash"]), 6)
            for row in conn.execute("SELECT account_id, cash FROM accounts ORDER BY account_id")
        },
        "ledger": [
            (str(row["account_id"]), str(row["asset_type"]), str(row["symbol"]), float(row["delta"]), str(row["event_id"]))
            for row in conn.execute(
                "SELECT account_id, asset_type, symbol, delta, event_id FROM ledger_entries ORDER BY rowid"
            )
        ],
        "events": [
            str(row["event_id"])
            for row in conn.execute("SELECT event_id FROM events ORDER BY rowid")
        ],
    }


def _issue_right(credential_id: str, *, holder_id: str, issuer_id: str = "project:issuer") -> None:
    rights_service.issue_credential(
        credential_id=credential_id,
        kind="SHIPPING_SLOT",
        issuer_id=issuer_id,
        holder_id=holder_id,
        subject_id=f"subject-{credential_id}",
        event_id=f"issue-{uuid4().hex}",
        expires_at=NOW + timedelta(days=1),
        now=NOW,
    )


def _norm_accounts(value, mapping: dict[str, str]):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    for old, new in mapping.items():
        text = text.replace(old, new)
    return json.loads(text)


def _blob(value) -> str:
    return json.dumps(value, ensure_ascii=False)


class _FailOnRuleExecutedEventStore(SqliteEventStore):
    def append(self, event) -> None:
        event_type = getattr(event, "event_type", "")
        text = str(getattr(event_type, "value", event_type))
        if "rule_executed" in text.lower():
            raise RuntimeError("injected rule event failure")
        super().append(event)

__all__ = [
    'T0',
    'T1',
    'T2',
    'NOW',
    'env',
    '_service',
    '_transfer',
    '_rule',
    '_sha_terms',
    '_create_contract',
    '_manual_contract',
    '_rule_contract',
    '_events',
    '_events_like',
    '_rule_events',
    '_settled_events',
    '_defaulted_events',
    '_ledger_rows',
    '_cash',
    '_right_row',
    '_fingerprint',
    '_issue_right',
    '_norm_accounts',
    '_blob',
    '_FailOnRuleExecutedEventStore',
]
