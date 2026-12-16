"""P4 只读查询边界与观察者视角 (设计14 §7-§8).

Internal service functions are the boundary; no HTTP route is introduced.
The same facts are queried by a party, a counterparty, an unrelated observer
and the public audience.  Every query must be read-only and deterministic.
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.infra.sqlite import db as db_module
from ifrontier.infra.sqlite import schema
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services import rights as rights_service
from ifrontier.services.contracts import ContractService
from ifrontier.services.economic_explain import (
    compare_account_paths,
    explain_account_period,
    explain_contract,
    explain_contract_execution,
    explain_public_history,
    explain_role_review,
    explain_settlement_event,
)


T0 = "2026-12-16T09:00:00+00:00"
T1 = "2026-12-16T12:00:00+00:00"


class _Env:
    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.rooms = []

    def new_room(self) -> str:
        rid = f"query-{uuid4().hex[:12]}"
        room_id_var.set(rid)
        schema.init_schema()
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


def _fingerprint() -> dict:
    conn = get_connection()
    tables = ("accounts", "positions", "ledger_entries", "contracts", "events", "rights", "right_events", "game_meta")
    out = {
        table: conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"]
        for table in tables
    }
    out["cash"] = {
        row["account_id"]: round(float(row["cash"]), 6)
        for row in conn.execute("SELECT account_id, cash FROM accounts ORDER BY account_id")
    }
    out["events"] = [
        row["event_id"] for row in conn.execute("SELECT event_id FROM events ORDER BY rowid")
    ]
    return out


def _service() -> ContractService:
    return ContractService(SqliteEventStore())


def _transfer(from_account: str, to_account: str, quantity, *, asset_type="CASH", symbol="CASH"):
    return {
        "from": from_account,
        "to": to_account,
        "asset_type": asset_type,
        "symbol": symbol,
        "quantity": quantity,
    }


def _rule(rule_id: str, transfers, *, condition=True):
    return {
        "rule_id": rule_id,
        "schedule": {"type": "once"},
        "condition": condition,
        "actions": {"transfers": transfers},
    }


def _create_contract(service, *, title, rules, parties, required_signers, creator, memo=None):
    terms = {"rules": rules}
    if memo is not None:
        terms["memo"] = memo
    cid = service.create_contract(
        kind="RULES",
        title=title,
        terms=terms,
        parties=list(parties),
        required_signers=list(required_signers),
        actor_id=creator,
    )
    for signer in required_signers:
        service.sign_contract(contract_id=cid, signer=signer)
    service.activate_contract(contract_id=cid, actor_id=creator)
    return cid


def test_query_boundary_covers_all_read_capabilities_and_observer_views(env):
    room = env.new_room()
    env.set_time(T0)
    with env.use(room):
        for account, cash in (
            ("user:alice", 100000.0),
            ("user:bob", 0.0),
            ("user:issuer", 0.0),
            ("user:mallory", 0.0),
        ):
            create_account(account, owner_type="user", initial_cash=cash)
        rights_service.issue_credential(
            credential_id="right:slot",
            kind="TRANSFERABLE_RIGHT",
            issuer_id="user:issuer",
            holder_id="user:alice",
            subject_id="slot:one",
            event_id="issue:slot",
            expires_at=datetime.fromisoformat(T0) + timedelta(hours=3),
            now=T0,
        )
        service = _service()
        secret_memo = "SECRET-MEMO-ONLY-PARTIES-SEE"
        cid = _create_contract(
            service,
            title="private swap",
            rules=[
                _rule(
                    "r_swap",
                    [
                        _transfer("user:alice", "user:bob", 7000.0),
                        _transfer("user:alice", "user:bob", 1.0, asset_type="RIGHT", symbol="right:slot"),
                    ],
                )
            ],
            parties=["user:alice", "user:bob"],
            required_signers=["user:alice", "user:bob"],
            creator="user:alice",
            memo=secret_memo,
        )
        service.run_rules(contract_id=cid, actor_id="user:alice")
        conn = get_connection()
        rule_row = conn.execute(
            "SELECT event_id, payload_json FROM events WHERE contract_id = ? "
            "AND lower(event_type) LIKE '%rule_executed%' ORDER BY rowid",
            (cid,),
        ).fetchone()
        rule_event_id = str(rule_row["event_id"])
        settlement_id = str(json.loads(rule_row["payload_json"])["settlement_event_id"])

        before = _fingerprint()

        # 1) Single transaction explanation and execution receipt.
        alice_exec = explain_contract_execution(cid, observer="user:alice", rule_id="r_swap")
        bob_exec = explain_contract_execution(cid, observer="user:bob", rule_id="r_swap")
        alice_contract = explain_contract(cid, observer="user:alice")
        # 2) Account period and reconciliation.
        alice_period = explain_account_period(
            "user:alice", observer="user:alice", from_at=T0, to_at=T1
        )
        bob_period = explain_account_period(
            "user:bob", observer="user:bob", from_at=T0, to_at=T1
        )
        # 3) Settlement receipt by its own identity.
        settlement = explain_settlement_event(settlement_id, observer="user:alice")
        # 4) Public history, role review (no scenario), and authorized comparison.
        public = explain_public_history()
        role_review = explain_role_review("bank", observer="user:bank")
        comparison = compare_account_paths(
            "user:alice",
            observer="user:alice",
            from_at=T0,
            to_at=T1,
            baselines=[
                {
                    "label": "if no swap",
                    "opening_cash": 100000.0,
                    "flows": [],
                    "assumptions": ["no swap"],
                }
            ],
        )

        # All queries are read-only and deterministic within the room.
        assert _fingerprint() == before
        assert explain_contract_execution(
            cid, observer="user:alice", rule_id="r_swap"
        ) == alice_exec
        assert explain_contract(cid, observer="user:alice") == alice_contract
        assert explain_account_period(
            "user:alice", observer="user:alice", from_at=T0, to_at=T1
        ) == alice_period
        assert compare_account_paths(
            "user:alice",
            observer="user:alice",
            from_at=T0,
            to_at=T1,
            baselines=[
                {
                    "label": "if no swap",
                    "opening_cash": 100000.0,
                    "flows": [],
                    "assumptions": ["no swap"],
                }
            ],
        ) == comparison

        # Observer scopes: parties may see the private contract; an unrelated
        # observer and the public audience see no title, memo, amount or target.
        assert alice_exec["status"] == "ok" and bob_exec["status"] == "ok"
        assert "SECRET-MEMO" not in json.dumps(alice_exec["summary"], ensure_ascii=False)
        assert alice_exec["recorded_claims"]["memo"] == secret_memo
        assert alice_exec["identity"]["triggered_by"] == "user:alice"
        assert bob_exec["recorded_claims"]["memo"] == secret_memo
        mallory_exec = explain_contract_execution(cid, observer="user:mallory", rule_id="r_swap")
        missing_exec = explain_contract_execution(
            str(uuid4()), observer="user:mallory", rule_id="r_swap"
        )
        assert mallory_exec == missing_exec
        assert mallory_exec["status"] == "denied"
        mallory_blob = json.dumps(mallory_exec, ensure_ascii=False)
        for secret in ("SECRET-MEMO", "private swap", "7000", "right:slot"):
            assert secret not in mallory_blob
        redacted = explain_contract_execution(
            cid, observer="public", audience="public"
        )
        assert redacted["audience"] == "public"
        redacted_blob = json.dumps(redacted, ensure_ascii=False)
        for secret in ("SECRET-MEMO", "private swap", "7000", "user:alice"):
            assert secret not in redacted_blob

        # Counterparty cannot read another account's period or comparison.
        denied_period = explain_account_period("user:alice", observer="user:bob")
        missing_period = explain_account_period("user:ghost", observer="user:bob")
        assert denied_period == missing_period
        assert denied_period["status"] == "denied"
        denied_compare = compare_account_paths(
            "user:alice",
            observer="user:bob",
            baselines=[{"opening_cash": 0.0, "flows": []}],
        )
        missing_compare = compare_account_paths(
            "user:ghost",
            observer="user:bob",
            baselines=[{"opening_cash": 0.0, "flows": []}],
        )
        assert denied_compare == missing_compare
        assert denied_compare["status"] == "denied"
        assert explain_role_review("bank", observer="user:alice")["status"] == "denied"
        assert role_review["status"] == "no_scenario"
        assert public["status"] == "ok" and public["entries"] == []

        # The concrete facts are present and traceable.
        assert alice_exec["actual"]["cash_total"] == pytest.approx(7000.0)
        assert alice_exec["claims"]["can_claim_money_arrived"] is True
        assert alice_exec["claims"]["can_claim_rights_transferred"] is True
        assert alice_exec["actual"]["state"] == "paid"
        assert alice_exec["evidence"] and all("kind" in item for item in alice_exec["evidence"])
        assert any(item.get("kind") == "event" and item.get("event_id") == rule_event_id for item in alice_exec["evidence"])
        assert any(item.get("kind") == "ledger_entry" for item in alice_exec["evidence"])
        assert any(item.get("kind") == "right_event" for item in alice_exec["evidence"])
        assert alice_exec["unknowns"], "independent debt/occupancy must stay unknown, not zero"
        assert alice_exec["coverage"]["complete"] is True
        assert alice_contract["executions"] and alice_contract["control"]["status"] == "no_pending_rules"
        assert alice_period["reconciliation"]["cash_delta_period"] == pytest.approx(-7000.0)
        assert alice_period["reconciliation"]["cash_closing"] == pytest.approx(93000.0)
        assert alice_period["reconciliation"]["cash_opening_implied"] == pytest.approx(100000.0)
        assert alice_period["rights"]["by_credential"]["right:slot"]["transfers_out"] == 1
        assert bob_period["rights"]["by_credential"]["right:slot"]["transfers_in"] == 1
        assert settlement["status"] == "ok"
        assert comparison["comparison"]["writes_ledger"] is False
        assert comparison["comparison"]["actual"]["cash_ending"] == pytest.approx(93000.0)
        assert comparison["comparison"]["actual"]["cash_delta_period"] == pytest.approx(-7000.0)
        assert comparison["comparison"]["baselines"][0]["ending_cash"] == pytest.approx(100000.0)
        assert comparison["comparison"]["baselines"][0]["actual_advantage_vs_baseline"] == pytest.approx(-7000.0)

        # Closing and reopening the SQLite connection (restart/reconnect) yields
        # the same explanation from the committed evidence.
        snap_before = explain_contract_execution(cid, observer="user:alice", rule_id="r_swap")
        close_connection(room)
        room_id_var.set(room)
        snap_after = explain_contract_execution(cid, observer="user:alice", rule_id="r_swap")
        assert snap_after == snap_before


def test_comparison_baseline_is_bounded_and_does_not_write(env):
    room = env.new_room()
    env.set_time(T0)
    with env.use(room):
        create_account("user:payer", owner_type="user", initial_cash=100000.0)
        create_account("user:payee", owner_type="user", initial_cash=0.0)
        create_account("user:other", owner_type="user", initial_cash=0.0)
        service = _service()
        cid = _create_contract(
            service,
            title="payment",
            rules=[_rule("r1", [_transfer("user:payer", "user:payee", 30000.0)])],
            parties=["user:payer", "user:payee"],
            required_signers=["user:payer", "user:payee"],
            creator="user:payer",
        )
        service.run_rules(contract_id=cid, actor_id="user:payer")
        before = _fingerprint()
        actual = explain_account_period(
            "user:payer", observer="user:payer", from_at=T0, to_at=T1
        )
        baselines = [
            {
                "label": "no payment",
                "opening_cash": 100000.0,
                "flows": [],
                "starting_point": "start of period",
                "assumptions": ["payment never happened"],
            },
            {
                "label": "partial payment",
                "opening_cash": 100000.0,
                "flows": [{"label": "partial out", "delta": -10000.0}],
                "starting_point": "same start; only one input changed",
                "assumptions": ["only 1 万 left the account"],
            },
        ]
        result = compare_account_paths(
            "user:payer",
            observer="user:payer",
            from_at=T0,
            to_at=T1,
            baselines=baselines,
        )
        assert _fingerprint() == before
        assert result["reconciliation"]["cash_delta_period"] == pytest.approx(-30000.0)
        assert result["reconciliation"]["cash_closing"] == pytest.approx(70000.0)
        b0, b1 = result["comparison"]["baselines"]
        assert b0["ending_cash"] == pytest.approx(100000.0)
        assert b0["actual_advantage_vs_baseline"] == pytest.approx(-30000.0)
        assert b1["ending_cash"] == pytest.approx(90000.0)
        assert b1["actual_advantage_vs_baseline"] == pytest.approx(-20000.0)
        assert b0["is_hypothetical"] is True and b0["writes_ledger"] is False
        assert b0["assumptions"] == ["payment never happened"]
        assert b1["starting_point"] == "same start; only one input changed"
        assert actual["reconciliation"] == result["reconciliation"]
        # Totals of actual and comparison stay in separate sections.
        assert "comparison" not in actual
        assert result["comparison"]["actual"]["cash_ending"] == pytest.approx(70000.0)
