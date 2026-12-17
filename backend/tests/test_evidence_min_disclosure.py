"""P0 execution-evidence access boundaries and minimal disclosure (设计 15 §三).

Acceptance coverage:

* a contract party may read terms, whether the rule executed, the overall
  condition result and the committed actual payment;
* raw account readings, availability (available/ratio/reason), shortfall
  amounts and default reason codes are disclosed only to the account's
  owner/controller (including ``project:<name>`` -> ``user:<name>``);
* two worlds that differ only in withheld private facts (balances or another
  contract's status) produce identical outputs for an unauthorised observer
  (explanations, redacted rule_events payloads, entry counts, reconnect/repeat
  reads), while the authorised owner/controller sees the real values;
* old events without evidence stay on the explicit ``unknown`` path;
* contract readability follows current parties/required/invited/signed/
  creator, never historical actors such as ``invited_by``/``terminated_by``;
* real HTTP is exercised with strict auth (token observer), 401/403 and
  compatibility-mode redaction.

All fixtures use isolated SQLite rooms under ``tmp_path`` and an explicit
per-test secret; the default database and any model/network are never touched.
"""

from __future__ import annotations

import json
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import api, room_engine, room_meta as room_meta_module
from ifrontier.app.main import app
from ifrontier.app.ws import hub
from ifrontier.infra.sqlite import db as db_module
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import schema
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.services import auth as auth_service
from ifrontier.services import rights as rights_service
from ifrontier.services.contracts import ContractService
from ifrontier.services.economic_explain import (
    explain_account_period,
    explain_contract,
    explain_contract_execution,
    explain_public_history,
    explain_settlement_event,
)
from ifrontier.services.explanations.access import (
    EvidenceAccess,
    contract_readable_by,
    redact_rule_executed_payload,
)

T0 = "2026-12-16T09:00:00+00:00"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_VOLATILE_KEYS = {
    "recorded_at",
    "ledger_recorded_at_min",
    "created_at",
    "updated_at",
    # Global commit ordering reflects unrelated earlier events (e.g. another
    # contract's execution in one world); it is not an account-private value.
    "commit_order",
    "ledger_order",
    "from_ledger_order",
    "to_ledger_order",
    # terms_digest is a deterministic hash of the contract's terms, and these
    # two worlds embed a random referenced-contract UUID inside the terms.
    # The digest difference comes from that UUID, not from the referenced
    # contract's private ACTIVE/SETTLED state (all readings stay withheld).
    "terms_digest",
}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class _Env:
    def __init__(self, monkeypatch):
        self.monkeypatch = monkeypatch
        self.rooms = []

    def new_room(self) -> str:
        rid = f"evaccess-{uuid4().hex[:12]}"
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


def _clear_game_time_env(monkeypatch) -> None:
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


@pytest.fixture
def env(tmp_path, monkeypatch):
    base = tmp_path / "evidence-rooms"

    def _db_path(rid: str) -> Path:
        room_dir = base / rid
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    monkeypatch.setattr(db_module, "_get_db_path", _db_path)
    _clear_game_time_env(monkeypatch)
    state = _Env(monkeypatch)
    try:
        yield state
    finally:
        for rid in state.rooms:
            close_connection(rid)
        room_id_var.set("default")


@pytest.fixture
def http_env(tmp_path, monkeypatch):
    """Strict-auth real HTTP room (real secret, isolated SQLite, no model)."""
    base = tmp_path / "evidence-http-rooms"
    base.mkdir(parents=True, exist_ok=True)
    room = f"evaccess-http-{uuid4().hex[:10]}"

    monkeypatch.setenv("IF_AUTH_REQUIRED", "1")
    monkeypatch.setenv("IF_AUTH_SECRET", f"evidence-min-disclosure-secret-{uuid4().hex}")
    monkeypatch.delenv("IF_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("IF_AUTH_TTL_SECONDS", raising=False)
    _clear_game_time_env(monkeypatch)
    assert auth_service.auth_required() is True

    monkeypatch.setattr(db_module, "_get_db_path", lambda rid: base / f"{rid}.db")
    monkeypatch.setattr(room_meta_module, "get_room_meta_path", lambda rid: base / f"{rid}-meta.json")
    monkeypatch.setattr(room_meta_module, "get_rooms_dir", lambda: base)
    monkeypatch.setattr(room_meta_module, "get_legacy_db_path", lambda: base / "legacy.db")
    monkeypatch.setattr(room_engine.room_manager, "is_room_active", lambda rid: True)
    monkeypatch.setattr(room_engine.room_manager, "get_room_engine", lambda rid: None)
    monkeypatch.setattr(api._commonbot_emergency_runner, "maybe_react", lambda **kw: [])

    token = room_id_var.set(room)
    schema.init_schema()
    for actor, cash in (
        (HTTP_ALICE, 13750.0),
        # Keep signers above the bankruptcy threshold: HTTP sign/activate
        # routes run settlement checks and a 0-cash account is read-only.
        (HTTP_BOB, 10000.0),
        (HTTP_CAROL, 10000.0),
        (HTTP_DAVE, 0.0),
    ):
        create_account(actor, owner_type="user", initial_cash=cash)
        news_db.create_user(actor)

    tokens: dict[str, str] = {}
    state = SimpleNamespace(room=room, tokens=tokens, client=TestClient(app))

    def claim(actor: str):
        resp = state.client.post(
            "/auth/claim", json={"actor_id": actor}, headers={"X-Room-Id": room}
        )
        if resp.status_code == 200:
            tokens[actor] = resp.json()["token"]
        return resp

    def auth(actor: str) -> dict[str, str]:
        if actor not in tokens:
            resp = claim(actor)
            assert resp.status_code == 200, resp.text
        return {"X-Room-Id": room, "X-Player-Token": tokens[actor]}

    def rebuild_client() -> TestClient:
        try:
            state.client.close()
        except Exception:
            pass
        close_connection(room)
        state.client = TestClient(app)
        return state.client

    state.claim = claim
    state.auth = auth
    state.rebuild_client = rebuild_client
    try:
        yield state
    finally:
        for key in list(hub._channels):
            if key.startswith(f"room:{room}:"):
                hub._channels.pop(key, None)
        close_connection(room)
        room_id_var.reset(token)


HTTP_ALICE = "user:alice"
HTTP_BOB = "user:bob"
HTTP_CAROL = "user:carol"
HTTP_DAVE = "user:dave"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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


def _rule(rule_id: str, transfers, *, condition=True, schedule=None):
    return {
        "rule_id": rule_id,
        "schedule": schedule or {"type": "once"},
        "condition": condition,
        "actions": {"transfers": transfers},
    }


def _create_contract(
    service: ContractService,
    *,
    title: str,
    rules,
    parties,
    required_signers,
    creator: str,
    default_policy=None,
    kind: str = "RULES",
    terms=None,
    signers=None,
    activate: bool = True,
) -> str:
    if terms is None:
        terms = {"rules": rules}
    if default_policy is not None:
        terms["default_policy"] = default_policy
    cid = service.create_contract(
        kind=kind,
        title=title,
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


def _rule_event_rows(contract_id: str) -> list[dict]:
    rows = get_connection().execute(
        "SELECT event_id, payload_json FROM events WHERE contract_id = ? "
        "AND lower(event_type) LIKE '%rule_executed%' ORDER BY rowid",
        (contract_id,),
    ).fetchall()
    return [
        {"event_id": str(row["event_id"]), "payload": json.loads(row["payload_json"] or "{}")}
        for row in rows
    ]


def _fingerprint() -> dict:
    conn = get_connection()
    tables = (
        "accounts",
        "positions",
        "ledger_entries",
        "contracts",
        "events",
        "rights",
        "right_events",
        "game_meta",
    )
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


def _normalise(value):
    """Normalise non-economic identifiers/wall-clock fields for world comparison."""

    if isinstance(value, dict):
        return {
            key: _normalise(item)
            for key, item in value.items()
            if key not in _VOLATILE_KEYS
        }
    if isinstance(value, list):
        return [_normalise(item) for item in value]
    if isinstance(value, str):
        return UUID_RE.sub("<id>", value)
    return value


def _blob(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _default_world(env, *, cash: float):
    """One defaulted world whose only private difference is the payer balance."""

    room = env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=cash)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    create_account("user:other", owner_type="user", initial_cash=0.0)
    service = _service()
    condition = {"op": ">=", "left": {"var": "cash:user:payer"}, "right": 5000}
    cid = _create_contract(
        service,
        title="default world",
        rules=[_rule("r_def", [_transfer("user:payer", "user:payee", 40000.0)], condition=condition)],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        default_policy={"params": {"min_fill_ratio": 1.0}},
    )
    service.run_rules(contract_id=cid, actor_id="user:payer")
    rows = _rule_event_rows(cid)
    assert len(rows) == 1
    sid = rows[0]["payload"]["settlement_event_id"]
    raw_payload = rows[0]["payload"]
    views = {
        "payer": explain_contract_execution(cid, observer="user:payer", rule_id="r_def"),
        "payee": explain_contract_execution(cid, observer="user:payee", rule_id="r_def"),
        "contract_payee": explain_contract(cid, observer="user:payee"),
        "settlement_payee": explain_settlement_event(sid, observer="user:payee"),
        "other": explain_contract_execution(cid, observer="user:other", rule_id="r_def"),
        "raw_payload": raw_payload,
        "cid": cid,
        "sid": sid,
    }
    return room, views


# ---------------------------------------------------------------------------
# 1. Sender/recipient/third-party matrix with a recorded condition + formula read
# ---------------------------------------------------------------------------


def test_expr_reads_and_formula_quantity_withheld_from_counterparty(env):
    room = env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=10000.0)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    create_account("user:other", owner_type="user", initial_cash=0.0)
    service = _service()
    condition = {"op": ">=", "left": {"var": "cash:user:payer"}, "right": 5000}
    quantity = {"expr": {"op": "min", "args": [3000, {"var": "cash:user:payer"}]}}
    cid = _create_contract(
        service,
        title="expression condition",
        rules=[_rule("r_expr", [_transfer("user:payer", "user:payee", quantity)], condition=condition)],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
    )
    service.run_rules(contract_id=cid, actor_id="user:payer")
    assert get_snapshot("user:payer").cash == pytest.approx(7000.0)
    assert get_snapshot("user:payee").cash == pytest.approx(3000.0)

    raw_rows = _rule_event_rows(cid)
    assert len(raw_rows) == 1
    raw_payload = raw_rows[0]["payload"]
    sid = raw_payload["settlement_event_id"]
    # The stored event keeps the evidence; only observer-scoped outputs redact.
    assert raw_payload["condition_evidence"]["reads"][0]["value"] == pytest.approx(10000.0)
    assert raw_payload["transfer_evidence"]["quantity_reads"][0]["quantity"] == pytest.approx(3000.0)

    before = _fingerprint()
    payer = explain_contract_execution(cid, observer="user:payer", rule_id="r_expr")
    payee = explain_contract_execution(cid, observer="user:payee", rule_id="r_expr")
    other = explain_contract_execution(cid, observer="user:other", rule_id="r_expr")
    missing = explain_contract_execution(str(uuid4()), observer="user:other", rule_id="r_expr")
    assert _fingerprint() == before

    # --- authorised account owner: real values are visible. ---
    assert payer["status"] == "ok"
    assert payer["condition"]["result"] is True
    assert payer["condition"]["readings"][0]["ref"] == "cash:user:payer"
    assert payer["condition"]["readings"][0]["value"] == pytest.approx(10000.0)
    assert payer["condition"]["recorded_reads"] == [{"ref": "cash:user:payer", "value": 10000.0}]
    payer_comparison = payer["condition"]["recorded_comparisons"][0]
    assert payer_comparison["left_value"] == pytest.approx(10000.0)
    assert payer_comparison["right_value"] == 5000
    assert payer_comparison["result"] is True
    assert payer["formula"]["cash_total"] == pytest.approx(3000.0)
    assert payer["formula"]["legs"][0]["formula_quantity"] == pytest.approx(3000.0)
    assert payer["formula"]["legs"][0]["reads"][0]["value"] == pytest.approx(10000.0)
    payer_te = payer["transfer_evidence"]
    assert payer_te["quantity_reads"][0]["quantity"] == pytest.approx(3000.0)
    assert payer_te["quantity_reads"][0]["reads"][0]["value"] == pytest.approx(10000.0)
    assert payer_te["availability"][0]["required"] == pytest.approx(3000.0)
    assert payer_te["availability"][0]["available"] == pytest.approx(10000.0)
    assert payer_te["availability"][0]["ratio"] == pytest.approx(10000.0 / 3000.0)
    assert payer_te["availability"][0]["reason"] == "ok"
    assert payer["coverage"].get("redacted") is not True

    # --- counterparty: overall result and actual payment stay; private values go. ---
    assert payee["status"] == "ok"
    assert payee["execution"]["executed"] is True
    assert payee["condition"]["result"] is True
    assert payee["actual"]["state"] == "paid"
    assert payee["actual"]["cash_total"] == pytest.approx(3000.0)
    assert payee["actual"]["legs"][0]["from"] == "user:payer"
    assert payee["actual"]["legs"][0]["to"] == "user:payee"
    assert payee["actual"]["legs"][0]["quantity"] == pytest.approx(3000.0)
    assert payee["claims"]["can_claim_money_arrived"] is True

    payee_reading = payee["condition"]["readings"][0]
    assert payee_reading["ref"] == "cash:user:payer"
    assert payee_reading["value"] is None
    assert payee_reading["value_status"] == "insufficient_permission"
    assert payee_reading["redacted"] is True
    assert payee["condition"]["recorded_reads"][0]["ref"] == "cash:user:payer"
    assert payee["condition"]["recorded_reads"][0]["value"] is None
    assert payee["condition"]["recorded_reads"][0]["value_status"] == "insufficient_permission"
    payee_comparison = payee["condition"]["recorded_comparisons"][0]
    assert payee_comparison["op"] == ">="
    assert payee_comparison["left_value"] is None
    assert payee_comparison["right_value"] is None
    assert payee_comparison["result"] is None
    assert payee_comparison["permission"] == "insufficient_permission"
    # Analysis comparisons also lose branch results/values for withheld refs.
    assert payee["condition"]["comparisons"][0]["result"] is None
    assert payee["condition"]["comparisons"][0]["left"]["value"] is None
    assert payee["condition"]["read_constraints"] == []

    payee_formula = payee["formula"]
    assert payee_formula["status"] in {"unknown", "partial"}
    assert payee_formula["cash_total"] is None
    assert payee_formula["legs"][0]["formula_quantity"] is None
    assert payee_formula["legs"][0]["formula_status"] == "insufficient_permission"
    assert payee_formula["legs"][0]["reads"][0]["value"] is None
    assert payee_formula["legs"][0]["reads"][0]["value_status"] == "insufficient_permission"
    assert "insufficient_permission" in payee_formula["notes"][-1]

    payee_te = payee["transfer_evidence"]
    assert payee_te["quantity_reads"][0]["quantity"] is None
    assert payee_te["quantity_reads"][0]["quantity_status"] == "insufficient_permission"
    assert payee_te["quantity_reads"][0]["reads"][0]["value"] is None
    assert payee_te["quantity_reads"][0]["reads"][0]["value_status"] == "insufficient_permission"
    payee_avail = payee_te["availability"][0]
    assert payee_avail["from"] == "user:payer"
    assert payee_avail["required"] is None
    assert payee_avail["required_status"] == "insufficient_permission"
    assert payee_avail["available"] is None
    assert payee_avail["ratio"] is None
    assert payee_avail["reason"] == "insufficient_permission"
    assert payee_avail["redacted"] is True
    # Actual paid legs remain visible as the contract result.
    assert payee_te["scaled_legs"][0]["quantity"] == pytest.approx(3000.0)
    assert payee["coverage"]["redacted"] is True
    assert payee["coverage"]["complete"] is False
    assert payee["coverage"]["degraded"] is True
    assert "insufficient_permission" in payee["coverage"]["missing"]
    assert "10000" not in _blob(payee)
    assert "insufficient_cash" not in _blob(payee)

    # Contract-level and settlement-by-id paths apply the same policy.
    payee_contract = explain_contract(cid, observer="user:payee")
    assert payee_contract["actual_totals"]["cash_total"] == pytest.approx(3000.0)
    assert payee_contract["executions"][0]["execution"]["executed"] is True
    assert payee_contract["executions"][0]["actual"]["state"] == "paid"
    assert "10000" not in _blob(payee_contract)
    payee_settlement = explain_settlement_event(sid, observer="user:payee")
    assert payee_settlement["status"] == "ok"
    assert payee_settlement["actual"]["cash_total"] == pytest.approx(3000.0)
    assert payee_settlement["condition"]["recorded_reads"][0]["value"] is None
    assert "10000" not in _blob(payee_settlement)

    # --- non-party and public: generic denial/redaction, no existence oracle. ---
    assert other == missing
    assert other["status"] == "denied"
    other_contract = explain_contract(cid, observer="user:other")
    missing_contract = explain_contract(str(uuid4()), observer="user:other")
    assert other_contract == missing_contract
    assert other_contract["status"] == "denied"
    other_settlement = explain_settlement_event(sid, observer="user:other")
    missing_settlement = explain_settlement_event(str(uuid4()), observer="user:other")
    assert other_settlement == missing_settlement
    assert other_settlement["status"] == "denied"
    public = explain_contract_execution(cid, observer="public", audience="public")
    assert public["status"] == "redacted"
    for secret in ("expression condition", "10000", "user:payer", "user:payee"):
        assert secret not in _blob(public)

    # --- read-only / repeat / reconnect stability. ---
    payee_again = explain_contract_execution(cid, observer="user:payee", rule_id="r_expr")
    assert payee_again == payee
    assert explain_contract(cid, observer="user:payee") == payee_contract
    assert _fingerprint() == before
    close_connection(room)
    room_id_var.set(room)
    assert explain_contract_execution(cid, observer="user:payee", rule_id="r_expr") == payee
    assert explain_contract_execution(cid, observer="user:payer", rule_id="r_expr") == payer
    assert _fingerprint() == before


# ---------------------------------------------------------------------------
# 2. Two worlds differing only in withheld balance -> identical unauthorised output
# ---------------------------------------------------------------------------


def test_two_worlds_withheld_balances_produce_identical_unauthorised_output(env):
    room_a, a = _default_world(env, cash=13750.0)
    room_b, b = _default_world(env, cash=28750.0)

    # Contract outcome is the same in both worlds: condition true, executed,
    # defaulted at fill_ratio=0, actual payment zero.
    for world in (a, b):
        payee = world["payee"]
        assert payee["status"] == "ok"
        assert payee["condition"]["result"] is True
        assert payee["execution"]["executed"] is True
        assert payee["actual"]["state"] == "executed_zero_paid"
        assert payee["actual"]["cash_total"] == 0.0
        assert payee["default_evidence"]["default_occurred"] is True
        assert payee["default_evidence"]["fill_ratio"] == 0.0

    # Authorised owner sees the real, different balances (and ratios).
    for world, cash in ((a, 13750.0), (b, 28750.0)):
        payer = world["payer"]
        assert payer["condition"]["readings"][0]["value"] == pytest.approx(cash)
        assert payer["condition"]["recorded_comparisons"][0]["left_value"] == pytest.approx(cash)
        assert payer["transfer_evidence"]["availability"][0]["available"] == pytest.approx(cash)
        assert payer["transfer_evidence"]["availability"][0]["ratio"] == pytest.approx(cash / 40000.0)
        assert payer["transfer_evidence"]["availability"][0]["reason"] == "insufficient_cash"
        assert payer["transfer_evidence"]["raw_global_ratio"] == pytest.approx(cash / 40000.0)
        assert payer["default_evidence"]["reason_codes"] == ["insufficient_cash"]
        assert payer["default_evidence"]["policy_causes"] == ["min_fill_ratio"]
        assert payer["default_evidence"]["shortfall_by_from"]["user:payer"]["CASH:CASH"] == pytest.approx(40000.0)
        assert payer["formula"]["shortfall_vs_actual"]["cash_total"] == pytest.approx(40000.0)
        assert "资金不足" in payer["summary"]
        assert f"{int(cash)}" in _blob(payer)
    assert _normalise(a["payer"]) != _normalise(b["payer"])

    # Unauthorised counterparty: every observable output is identical.
    assert _normalise(a["payee"]) == _normalise(b["payee"])
    assert _normalise(a["contract_payee"]) == _normalise(b["contract_payee"])
    assert _normalise(a["settlement_payee"]) == _normalise(b["settlement_payee"])
    assert _normalise(a["other"]) == _normalise(b["other"])
    assert a["other"]["status"] == "denied"
    assert "13750" not in _blob(a["payee"]) and "28750" not in _blob(b["payee"])
    assert "insufficient_cash" not in _blob(a["payee"])
    assert "insufficient_cash" not in _blob(b["payee"])

    # Structure/counts are not a side channel: same readings, comparisons,
    # availability, leg and evidence counts in both worlds.
    for payee in (a["payee"], b["payee"]):
        assert len(payee["condition"]["readings"]) == 1
        assert len(payee["condition"]["recorded_reads"]) == 1
        assert len(payee["condition"]["recorded_comparisons"]) == 1
        assert len(payee["transfer_evidence"]["quantity_reads"]) == 1
        assert len(payee["transfer_evidence"]["availability"]) == 1
        assert len(payee["transfer_evidence"]["scaled_legs"]) == 0
        assert len(payee["actual"]["legs"]) == 0
        assert payee["default_evidence"]["reason_codes"] == ["insufficient_permission"]
        assert payee["default_evidence"]["policy_causes"] == ["min_fill_ratio"]
        assert payee["default_evidence"]["reasons"][0]["available"] is None
        assert payee["default_evidence"]["reasons"][0]["ratio"] is None
        assert payee["default_evidence"]["reasons"][0]["reason"] == "insufficient_permission"
        assert payee["default_evidence"]["reasons"][0]["label"] == "无权查看可用量原因（insufficient_permission）"
        assert payee["default_evidence"]["reasons"][0]["required"] == pytest.approx(40000.0)
        assert payee["default_evidence"]["shortfall_by_from"]["user:payer"]["CASH:CASH"] is None
        assert payee["transfer_evidence"]["shortfall_by_from"]["user:payer"]["CASH:CASH"] is None
        assert payee["transfer_evidence"]["availability"][0]["available"] is None
        assert payee["transfer_evidence"]["availability"][0]["ratio"] is None
        assert payee["transfer_evidence"]["availability"][0]["reason"] == "insufficient_permission"
        assert payee["transfer_evidence"]["availability"][0]["required"] == pytest.approx(40000.0)
        assert payee["transfer_evidence"]["raw_global_ratio"] is None
        assert payee["transfer_evidence"]["global_ratio"] is None
        assert payee["transfer_evidence"]["fill_ratio"] == 0.0
        assert payee["formula"]["cash_total"] == pytest.approx(40000.0)
        assert payee["formula"]["shortfall_vs_actual"]["cash_total"] is None
        assert payee["formula"]["shortfall_vs_actual"]["by_group"][0]["quantity"] is None
        assert payee["formula"]["shortfall_event"]["cash_total"] is None
        assert payee["formula"]["shortfall_event"]["by_group"][0]["quantity"] is None
        assert payee["coverage"]["redacted"] is True

    # The rule_events payload redaction is deterministic and identical too.
    a_payload = redact_rule_executed_payload(a["raw_payload"], "user:payee", contract_id=a["cid"])
    b_payload = redact_rule_executed_payload(b["raw_payload"], "user:payee", contract_id=b["cid"])
    assert _normalise(a_payload) == _normalise(b_payload)
    for payload in (a_payload, b_payload):
        assert payload["executed"] is True
        assert payload["condition_evidence"]["result"] is True
        assert payload["condition_evidence"]["reads"][0]["value"] is None
        assert payload["condition_evidence"]["comparisons"][0]["left_value"] is None
        assert payload["transfer_evidence"]["availability"][0]["available"] is None
        assert payload["transfer_evidence"]["availability"][0]["reason"] == "insufficient_permission"
        assert payload["transfer_evidence"]["shortfall_by_from"]["user:payer"]["CASH:CASH"] is None
        assert payload["transfer_evidence"]["raw_global_ratio"] is None
        assert payload["transfer_evidence"]["fill_ratio"] == 0.0
    assert "13750" not in _blob(a_payload) and "28750" not in _blob(b_payload)
    assert "insufficient_cash" not in _blob(a_payload)

    # Authorised owner payloads differ and carry the real availability/reason.
    a_owner_payload = redact_rule_executed_payload(a["raw_payload"], "user:payer", contract_id=a["cid"])
    b_owner_payload = redact_rule_executed_payload(b["raw_payload"], "user:payer", contract_id=b["cid"])
    assert a_owner_payload["transfer_evidence"]["availability"][0]["available"] == pytest.approx(13750.0)
    assert b_owner_payload["transfer_evidence"]["availability"][0]["available"] == pytest.approx(28750.0)
    assert a_owner_payload["transfer_evidence"]["availability"][0]["reason"] == "insufficient_cash"
    assert _normalise(a_owner_payload) != _normalise(b_owner_payload)

    # Compatibility mode without any observer withholds private readings too.
    anonymous = redact_rule_executed_payload(a["raw_payload"], None, contract_id=a["cid"])
    assert anonymous["executed"] is True
    assert anonymous["condition_evidence"]["result"] is True
    assert anonymous["condition_evidence"]["reads"][0]["value"] is None
    assert anonymous["transfer_evidence"]["availability"][0]["available"] is None
    assert anonymous["transfer_evidence"]["availability"][0]["reason"] == "insufficient_permission"
    assert "13750" not in _blob(anonymous)
    assert "insufficient_cash" not in _blob(anonymous)

    # Reconnect/repeat stability for the unauthorised explanation.
    with env.use(room_a):
        assert explain_contract_execution(a["cid"], observer="user:payee", rule_id="r_def") == a["payee"]
    with env.use(room_b):
        before_reconnect = explain_contract_execution(b["cid"], observer="user:payee", rule_id="r_def")
        assert before_reconnect == b["payee"]
        close_connection(room_b)
        room_id_var.set(room_b)
        assert explain_contract_execution(b["cid"], observer="user:payee", rule_id="r_def") == b["payee"]


# ---------------------------------------------------------------------------
# 3. Project account: project:<name> self and user:<name> controller both read;
#    the payee and third parties do not.
# ---------------------------------------------------------------------------


def test_project_account_self_and_controller_read_but_counterparty_does_not(env):
    room = env.new_room()
    env.set_time(T0)
    create_account("project:fund", owner_type="project", initial_cash=10000.0)
    create_account("user:fund", owner_type="user", initial_cash=0.0)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    create_account("user:other", owner_type="user", initial_cash=0.0)
    service = _service()
    condition = {"op": ">=", "left": {"var": "cash:project:fund"}, "right": 5000}
    cid = _create_contract(
        service,
        title="project funded",
        rules=[_rule("r_proj", [_transfer("project:fund", "user:payee", 2000.0)], condition=condition)],
        parties=["project:fund", "user:fund", "user:payee"],
        required_signers=["user:fund", "user:payee"],
        creator="user:fund",
    )
    service.run_rules(contract_id=cid, actor_id="user:fund")
    assert get_snapshot("project:fund").cash == pytest.approx(8000.0)
    assert get_snapshot("user:payee").cash == pytest.approx(2000.0)

    # Access primitives: project self and its user controller, not others.
    assert EvidenceAccess("project:fund").account_authorized("project:fund") is True
    assert EvidenceAccess("user:fund").account_authorized("project:fund") is True
    assert EvidenceAccess("user:payee").account_authorized("project:fund") is False
    assert EvidenceAccess("user:other").account_authorized("project:fund") is False
    assert EvidenceAccess("user:fund").ref_authorized("cash:project:fund") is True
    assert EvidenceAccess("user:fund").ref_authorized("pos:project:fund:BLUEGOLD") is True
    assert EvidenceAccess("user:fund").ref_authorized("price:BLUEGOLD") is True
    assert EvidenceAccess("user:payee").ref_authorized("cash:project:fund") is False
    assert EvidenceAccess("user:payee").ref_authorized("pos:project:fund:BLUEGOLD") is False
    assert contract_readable_by("user:fund", cid) is True
    assert contract_readable_by("user:other", cid) is False

    self_view = explain_contract_execution(cid, observer="project:fund", rule_id="r_proj")
    controller_view = explain_contract_execution(cid, observer="user:fund", rule_id="r_proj")
    payee_view = explain_contract_execution(cid, observer="user:payee", rule_id="r_proj")
    other_view = explain_contract_execution(cid, observer="user:other", rule_id="r_proj")

    for view in (self_view, controller_view):
        assert view["status"] == "ok"
        assert view["condition"]["readings"][0]["value"] == pytest.approx(10000.0)
        assert view["transfer_evidence"]["quantity_reads"][0]["quantity"] == pytest.approx(2000.0)
        assert view["transfer_evidence"]["availability"][0]["available"] == pytest.approx(10000.0)
        assert view["transfer_evidence"]["availability"][0]["reason"] == "ok"
        assert view["actual"]["cash_total"] == pytest.approx(2000.0)

    assert payee_view["status"] == "ok"
    assert payee_view["condition"]["result"] is True
    assert payee_view["actual"]["cash_total"] == pytest.approx(2000.0)
    assert payee_view["condition"]["readings"][0]["value"] is None
    assert payee_view["condition"]["readings"][0]["value_status"] == "insufficient_permission"
    assert payee_view["transfer_evidence"]["availability"][0]["available"] is None
    assert payee_view["transfer_evidence"]["availability"][0]["reason"] == "insufficient_permission"
    assert payee_view["transfer_evidence"]["availability"][0]["required"] == pytest.approx(2000.0)
    assert payee_view["transfer_evidence"]["quantity_reads"][0]["quantity"] == pytest.approx(2000.0)
    assert "10000" not in _blob(payee_view)

    assert other_view["status"] == "denied"
    assert "10000" not in _blob(other_view)

    # Account-period explanation follows account_authority: controller and
    # project self can read it; counterparties/third parties get the same
    # generic denial as a missing account.
    controller_period = explain_account_period("project:fund", observer="user:fund")
    self_period = explain_account_period("project:fund", observer="project:fund")
    for period in (controller_period, self_period):
        assert period["status"] == "ok"
        assert period["reconciliation"]["cash_closing"] == pytest.approx(8000.0)
        assert period["reconciliation"]["cash_delta_period"] == pytest.approx(-2000.0)
    payee_period = explain_account_period("project:fund", observer="user:payee")
    missing_period = explain_account_period("project:ghost", observer="user:payee")
    assert payee_period == missing_period
    assert payee_period["status"] == "denied"
    assert "project:fund" not in _blob(payee_period)


# ---------------------------------------------------------------------------
# 3b. Position refs and RIGHT availability follow account authority too
# ---------------------------------------------------------------------------


def test_position_reads_and_right_availability_follow_account_authority(env):
    from datetime import datetime, timedelta, timezone

    room = env.new_room()
    env.set_time(T0)
    for actor in ("user:holder", "user:buyer", "user:other"):
        create_account(actor, owner_type="user", initial_cash=10000.0)
    rights_service.issue_credential(
        credential_id="right:slot",
        kind="TRANSFERABLE_RIGHT",
        issuer_id="user:buyer",
        holder_id="user:holder",
        subject_id="slot:one",
        event_id="issue:slot",
        expires_at=datetime.fromisoformat(T0) + timedelta(hours=4),
        now=T0,
    )
    service = _service()
    # The condition reads the buyer's position (authorised for the buyer);
    # the rule moves cash from the buyer and a RIGHT from the holder.
    condition = {"op": ">=", "left": {"var": "pos:user:buyer:BLUEGOLD"}, "right": 0}
    cid = _create_contract(
        service,
        title="right and position",
        rules=[
            _rule(
                "r_swap",
                [
                    _transfer("user:buyer", "user:holder", 100.0),
                    _transfer("user:holder", "user:buyer", 1.0, asset_type="RIGHT", symbol="right:slot"),
                ],
                condition=condition,
            )
        ],
        parties=["user:holder", "user:buyer"],
        required_signers=["user:holder", "user:buyer"],
        creator="user:holder",
        default_policy={"params": {"min_fill_ratio": 1.0}},
    )
    service.run_rules(contract_id=cid, actor_id="user:holder")
    assert get_snapshot("user:buyer").cash == pytest.approx(9900.0)
    assert get_snapshot("user:holder").cash == pytest.approx(10100.0)

    buyer = explain_contract_execution(cid, observer="user:buyer", rule_id="r_swap")
    holder = explain_contract_execution(cid, observer="user:holder", rule_id="r_swap")
    other = explain_contract_execution(cid, observer="user:other", rule_id="r_swap")

    # Buyer: own position read and own cash availability visible; the holder's
    # RIGHT availability/reason is withheld (holder is not the buyer).
    assert buyer["status"] == "ok"
    assert buyer["condition"]["result"] is True
    assert buyer["condition"]["readings"][0]["ref"] == "pos:user:buyer:BLUEGOLD"
    assert buyer["condition"]["readings"][0]["value"] == pytest.approx(0.0)
    assert buyer["condition"]["recorded_comparisons"][0]["left_value"] == pytest.approx(0.0)
    buyer_avail = {
        item["from"]: item for item in buyer["transfer_evidence"]["availability"]
    }
    assert buyer_avail["user:buyer"]["available"] == pytest.approx(10000.0)
    assert buyer_avail["user:buyer"]["reason"] == "ok"
    assert buyer_avail["user:holder"]["required"] == pytest.approx(1.0)
    assert buyer_avail["user:holder"]["available"] is None
    assert buyer_avail["user:holder"]["ratio"] is None
    assert buyer_avail["user:holder"]["reason"] == "insufficient_permission"
    assert buyer_avail["user:holder"]["redacted"] is True
    assert buyer["transfer_evidence"]["raw_global_ratio"] is None
    assert buyer["transfer_evidence"]["global_ratio"] is None
    assert buyer["transfer_evidence"]["fill_ratio"] == 1.0
    # Actual outcome (cash + right transfer) remains visible.
    assert buyer["actual"]["cash_total"] == pytest.approx(100.0)
    assert buyer["claims"]["can_claim_rights_transferred"] is True
    assert len(buyer["rights"]["transfers"]) == 1
    assert buyer["rights"]["transfers"][0]["after"]["holder"] == "user:buyer"
    assert buyer["coverage"]["redacted"] is True

    # Holder: the buyer's position read is withheld; holder's own RIGHT
    # availability stays visible; the buyer's cash availability is withheld.
    assert holder["condition"]["result"] is True
    assert holder["condition"]["readings"][0]["ref"] == "pos:user:buyer:BLUEGOLD"
    assert holder["condition"]["readings"][0]["value"] is None
    assert holder["condition"]["readings"][0]["value_status"] == "insufficient_permission"
    assert holder["condition"]["recorded_comparisons"][0]["left_value"] is None
    assert holder["condition"]["recorded_comparisons"][0]["right_value"] is None
    holder_avail = {
        item["from"]: item for item in holder["transfer_evidence"]["availability"]
    }
    assert holder_avail["user:holder"]["available"] == pytest.approx(1.0)
    assert holder_avail["user:holder"]["ratio"] == pytest.approx(1.0)
    assert holder_avail["user:holder"]["reason"] == "ok"
    assert holder_avail["user:buyer"]["available"] is None
    assert holder_avail["user:buyer"]["ratio"] is None
    assert holder_avail["user:buyer"]["reason"] == "insufficient_permission"
    assert holder["transfer_evidence"]["raw_global_ratio"] is None
    assert holder["actual"]["cash_total"] == pytest.approx(100.0)
    assert holder["claims"]["can_claim_rights_transferred"] is True
    assert other["status"] == "denied"


# ---------------------------------------------------------------------------
# 4. Referenced contract status: branch results redacted for non-parties of
#    that referenced contract, even when overall result/outcome are identical.
# ---------------------------------------------------------------------------


def _referenced_status_world(env, *, settle_reference: bool):
    room = env.new_room()
    env.set_time(T0)
    for actor, cash in (
        ("user:a1", 1000.0),
        ("user:a2", 0.0),
        ("user:bp", 10000.0),
        ("user:br", 0.0),
    ):
        create_account(actor, owner_type="user", initial_cash=cash)
    service = _service()
    ref_cid = _create_contract(
        service,
        title="referenced status contract",
        rules=[_rule("r_ref", [_transfer("user:a1", "user:a2", 1.0)])],
        parties=["user:a1", "user:a2"],
        required_signers=["user:a1", "user:a2"],
        creator="user:a1",
    )
    if settle_reference:
        service.run_rules(contract_id=ref_cid, actor_id="user:a1")
        assert get_connection().execute(
            "SELECT status FROM contracts WHERE contract_id = ?", (ref_cid,)
        ).fetchone()["status"] == "SETTLED"
    else:
        assert get_connection().execute(
            "SELECT status FROM contracts WHERE contract_id = ?", (ref_cid,)
        ).fetchone()["status"] == "ACTIVE"

    condition = {
        "op": "or",
        "args": [
            {
                "op": "==",
                "left": {"var": f"contract.status:{ref_cid}"},
                "right": "ACTIVE",
            },
            {
                "op": "==",
                "left": {"var": f"contract.status:{ref_cid}"},
                "right": "SETTLED",
            },
            {
                "op": ">=",
                "left": {"var": f"contract.runs:{ref_cid}:r_ref"},
                "right": 1,
            },
        ],
    }
    # user:a1 is a party of both contracts; user:br is only a party of B.
    cid = _create_contract(
        service,
        title="status dependent payment",
        rules=[_rule("r_b", [_transfer("user:bp", "user:br", 100.0)], condition=condition)],
        parties=["user:bp", "user:br", "user:a1"],
        required_signers=["user:bp", "user:br"],
        creator="user:bp",
    )
    service.run_rules(contract_id=cid, actor_id="user:bp")
    assert get_snapshot("user:br").cash == pytest.approx(100.0)
    raw_payload = _rule_event_rows(cid)[0]["payload"]
    return {
        "room": room,
        "cid": cid,
        "ref_cid": ref_cid,
        "raw_payload": raw_payload,
        "recipient": explain_contract_execution(cid, observer="user:br", rule_id="r_b"),
        # user:a1 is a party of the referenced contract: real status visible.
        "authorised": explain_contract_execution(cid, observer="user:a1", rule_id="r_b"),
    }


def test_referenced_contract_status_branch_redacted_for_non_party_observer(env):
    world_active = _referenced_status_world(env, settle_reference=False)
    world_settled = _referenced_status_world(env, settle_reference=True)

    for world in (world_active, world_settled):
        view = world["recipient"]
        assert view["status"] == "ok"
        # Overall result / payment identical in both worlds.
        assert view["condition"]["result"] is True
        assert view["actual"]["cash_total"] == pytest.approx(100.0)
        assert view["transfer_evidence"]["quantity_reads"][0]["quantity"] == pytest.approx(100.0)
        assert view["transfer_evidence"]["availability"][0]["required"] == pytest.approx(100.0)
        assert view["transfer_evidence"]["availability"][0]["available"] is None
        assert view["transfer_evidence"]["availability"][0]["reason"] == "insufficient_permission"
        # The referenced status is visible in the clause expression (terms),
        # but its recorded value and branch outcomes are withheld.
        readings_by_ref = {item["ref"]: item for item in view["condition"]["readings"]}
        status_ref = f"contract.status:{world['ref_cid']}"
        runs_ref = f"contract.runs:{world['ref_cid']}:r_ref"
        assert status_ref in readings_by_ref and runs_ref in readings_by_ref
        for reading in readings_by_ref.values():
            assert reading["value"] is None
            assert reading["value_status"] == "insufficient_permission"
        assert len(view["condition"]["recorded_reads"]) == 2
        for record in view["condition"]["recorded_reads"]:
            assert record["value"] is None
            assert record["value_status"] == "insufficient_permission"
        recorded = view["condition"]["recorded_comparisons"]
        assert len(recorded) == 3
        for comparison in recorded:
            assert comparison["left_value"] is None
            assert comparison["right_value"] is None
            assert comparison["result"] is None
            assert comparison["permission"] == "insufficient_permission"
        assert len(view["condition"]["comparisons"]) == 3
        for comparison in view["condition"]["comparisons"]:
            assert comparison["result"] is None
        assert view["coverage"]["redacted"] is True

    # Non-party of the referenced contract sees identical output across worlds.
    assert _normalise(world_active["recipient"]) == _normalise(world_settled["recipient"])
    payload_a = redact_rule_executed_payload(
        world_active["raw_payload"], "user:br", contract_id=world_active["cid"]
    )
    payload_b = redact_rule_executed_payload(
        world_settled["raw_payload"], "user:br", contract_id=world_settled["cid"]
    )
    assert _normalise(payload_a) == _normalise(payload_b)
    for payload in (payload_a, payload_b):
        assert payload["condition_evidence"]["result"] is True
        assert len(payload["condition_evidence"]["comparisons"]) == 3
        for comparison in payload["condition_evidence"]["comparisons"]:
            assert comparison["result"] is None
            assert comparison["left_value"] is None
        assert len(payload["condition_evidence"]["reads"]) == 2
        for reading in payload["condition_evidence"]["reads"]:
            assert reading["value"] is None
        assert payload["executed"] is True
    # Even when the referenced contract is ACTIVE vs SETTLED, the non-party
    # cannot tell from the branch results.
    assert "ACTIVE" in _blob(payload_a)  # still in the clause expression (terms)

    # user:a1 is a party of the referenced contract: sees the real status and
    # the differing branch results.
    active_view = world_active["authorised"]
    settled_view = world_settled["authorised"]
    active_readings = {item["ref"]: item["value"] for item in active_view["condition"]["readings"]}
    settled_readings = {item["ref"]: item["value"] for item in settled_view["condition"]["readings"]}
    active_status_ref = f"contract.status:{world_active['ref_cid']}"
    active_runs_ref = f"contract.runs:{world_active['ref_cid']}:r_ref"
    settled_status_ref = f"contract.status:{world_settled['ref_cid']}"
    settled_runs_ref = f"contract.runs:{world_settled['ref_cid']}:r_ref"
    assert active_readings[active_status_ref] == "ACTIVE"
    assert active_readings[active_runs_ref] == pytest.approx(0.0)
    assert settled_readings[settled_status_ref] == "SETTLED"
    assert settled_readings[settled_runs_ref] == pytest.approx(1.0)
    active_results = [item["result"] for item in active_view["condition"]["recorded_comparisons"]]
    settled_results = [item["result"] for item in settled_view["condition"]["recorded_comparisons"]]
    assert active_results == [True, False, False]
    assert settled_results == [False, True, True]
    assert _normalise(active_view) != _normalise(settled_view)

    # A non-party cannot read the referenced contract itself.
    with env.use(world_active["room"]):
        assert explain_contract(world_active["ref_cid"], observer="user:br")["status"] == "denied"
        assert contract_readable_by("user:br", world_active["ref_cid"]) is False
        assert contract_readable_by("user:a1", world_active["ref_cid"]) is True


# ---------------------------------------------------------------------------
# 5. Old events without evidence keep the unknown path (no fabricated values)
# ---------------------------------------------------------------------------


def test_old_event_without_evidence_stays_unknown_and_redacts_only_derived_values(env):
    room = env.new_room()
    env.set_time(T0)
    create_account("user:payer", owner_type="user", initial_cash=13750.0)
    create_account("user:payee", owner_type="user", initial_cash=0.0)
    service = _service()
    condition = {"op": ">=", "left": {"var": "cash:user:payer"}, "right": 5000}
    cid = _create_contract(
        service,
        title="legacy evidence contract",
        rules=[_rule("r_old", [_transfer("user:payer", "user:payee", 40000.0)], condition=condition)],
        parties=["user:payer", "user:payee"],
        required_signers=["user:payer", "user:payee"],
        creator="user:payer",
        default_policy={"params": {"min_fill_ratio": 1.0}},
    )
    service.run_rules(contract_id=cid, actor_id="user:payer")
    rows = _rule_event_rows(cid)
    assert len(rows) == 1
    old_payload = dict(rows[0]["payload"])
    old_payload.pop("condition_evidence", None)
    old_payload.pop("transfer_evidence", None)
    conn = get_connection()
    before_strip_reads = _fingerprint()
    with conn:
        conn.execute(
            "UPDATE events SET payload_json = ? WHERE event_id = ?",
            (json.dumps(old_payload, ensure_ascii=False), rows[0]["event_id"]),
        )
    fingerprint_after_strip = _fingerprint()

    # Owner (authorised): old archive degrades to unknown reads / execution-path
    # formula, but is not redacted.
    owner = explain_contract_execution(cid, observer="user:payer", rule_id="r_old")
    assert owner["condition"]["evidence_status"] == "missing"
    assert owner["condition"]["readings"][0]["value"] is None
    assert owner["condition"]["readings"][0]["value_status"] == "unknown"
    assert owner["condition"]["recorded_reads"] == []
    assert owner["condition"]["recorded_comparisons"] == []
    assert owner["condition"]["read_constraints"][0]["ref"] == "cash:user:payer"
    assert owner["transfer_evidence"]["present"] is False
    assert owner["default_evidence"]["present"] is False
    assert owner["default_evidence"]["reason_codes"] == []
    assert owner["formula"]["source"] == "execution_path"
    assert owner["formula"]["cash_total"] == pytest.approx(40000.0)
    assert owner["formula"]["shortfall_event"]["cash_total"] == pytest.approx(40000.0)
    codes = {item["code"] for item in owner["unknowns"]}
    assert {"default_reason_not_recorded", "transfer_evidence_not_recorded", "variable_reads_not_recorded"} <= codes
    assert owner["coverage"].get("redacted") is not True

    # Counterparty: old unknown markers stay unknown; only values derived from
    # the withheld read/shortfall (the inequality bound, formula total derived
    # from shortfall, shortfall amounts) are withheld.
    payee = explain_contract_execution(cid, observer="user:payee", rule_id="r_old")
    assert payee["condition"]["evidence_status"] == "missing"
    assert payee["condition"]["readings"][0]["value"] is None
    assert payee["condition"]["readings"][0]["value_status"] == "unknown"
    assert payee["condition"]["recorded_reads"] == []
    assert payee["condition"]["recorded_comparisons"] == []
    constraint = payee["condition"]["read_constraints"][0]
    assert constraint["ref"] == "cash:user:payer"
    assert constraint.get("permission") == "insufficient_permission"
    assert "op" not in constraint and "value" not in constraint
    assert payee["transfer_evidence"]["present"] is False
    assert payee["default_evidence"]["present"] is False
    assert payee["default_evidence"]["reason_codes"] == []
    payee_codes = {item["code"] for item in payee["unknowns"]}
    assert "default_reason_not_recorded" in payee_codes
    assert "transfer_evidence_not_recorded" in payee_codes
    assert payee["formula"]["source"] == "execution_path"
    assert payee["formula"]["status"] in {"unknown", "partial"}
    assert payee["formula"]["cash_total"] is None
    assert payee["formula"]["by_group"][0]["quantity"] is None
    assert payee["formula"]["shortfall_event"]["by_group"][0]["quantity"] is None
    assert payee["formula"]["shortfall_event"]["cash_total"] is None
    assert payee["actual"]["state"] == "executed_zero_paid"
    assert payee["actual"]["cash_total"] == 0.0
    assert payee["coverage"]["redacted"] is True
    assert "insufficient_permission" in payee["coverage"]["missing"]
    assert "13750" not in _blob(payee)
    assert "insufficient_cash" not in _blob(payee)
    # Old payload has no evidence fields; redaction must not invent any.
    old_redacted = redact_rule_executed_payload(old_payload, "user:payee", contract_id=cid)
    assert "condition_evidence" not in old_redacted
    assert "transfer_evidence" not in old_redacted
    assert old_redacted["executed"] is True
    assert explain_contract_execution(cid, observer="user:payee", rule_id="r_old") == payee
    assert _fingerprint() == fingerprint_after_strip
    assert _fingerprint()["cash"] == before_strip_reads["cash"]


# ---------------------------------------------------------------------------
# 6. Contract readability: current standing only; invited-unsigned can read
#    terms; historical actor/inviter cannot.
# ---------------------------------------------------------------------------


def test_contract_readability_uses_current_standing_not_historical_actors(env):
    room = env.new_room()
    env.set_time(T0)
    for actor, cash in (
        ("user:alice", 13750.0),
        ("user:bob", 10000.0),
        ("user:carol", 10000.0),
        ("user:carol2", 10000.0),
        ("user:intruder", 10000.0),
        ("user:other", 10000.0),
    ):
        create_account(actor, owner_type="user", initial_cash=cash)
    service = _service()

    # Main contract: executed, with a private payer reading.
    condition = {"op": ">=", "left": {"var": "cash:user:alice"}, "right": 5000}
    cid = _create_contract(
        service,
        title="invitee readable",
        rules=[_rule("r_main", [_transfer("user:alice", "user:bob", 500.0)], condition=condition)],
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice", "user:bob"],
        creator="user:alice",
    )
    service.run_rules(contract_id=cid, actor_id="user:alice")
    service.invite_to_contract(contract_id=cid, invitee="user:carol", actor_id="user:alice")

    # Invited-but-unsigned observer can read the terms/receipts, but not the
    # payer's private reading.
    assert contract_readable_by("user:carol", cid) is True
    carol_contract = explain_contract(cid, observer="user:carol")
    assert carol_contract["status"] == "ok"
    assert carol_contract["terms"]["selected"]["status"] == "proven"
    assert carol_contract["actual_totals"]["cash_total"] == pytest.approx(500.0)
    assert "13750" not in _blob(carol_contract)
    carol_exec = explain_contract_execution(cid, observer="user:carol", rule_id="r_main")
    assert carol_exec["status"] == "ok"
    assert carol_exec["condition"]["result"] is True
    assert carol_exec["condition"]["readings"][0]["value"] is None
    assert carol_exec["condition"]["readings"][0]["value_status"] == "insufficient_permission"
    assert carol_exec["actual"]["cash_total"] == pytest.approx(500.0)
    assert "13750" not in _blob(carol_exec)

    # Historical terminated_by actor is not granted readability.
    terminated = _create_contract(
        service,
        title="terminated by outsider",
        rules=[],
        terms={"clauses": [{"text": "TERM-ONLY"}]},
        kind="CUSTOM",
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice", "user:bob"],
        creator="user:alice",
        activate=False,
    )
    service.sign_contract(contract_id=terminated, signer="user:alice")
    service.sign_contract(contract_id=terminated, signer="user:bob")
    service.terminate_contract(contract_id=terminated, actor_id="user:intruder", reason="test")
    assert contract_readable_by("user:intruder", terminated) is False
    assert explain_contract(terminated, observer="user:intruder")["status"] == "denied"
    assert explain_contract_execution(terminated, observer="user:intruder")["status"] == "denied"
    # Current parties keep reading it.
    assert explain_contract(terminated, observer="user:alice")["status"] == "ok"
    assert explain_contract(terminated, observer="user:bob")["status"] == "ok"
    assert contract_readable_by("user:bob", terminated) is True

    # Historical invited_by actor is not granted readability; the invitee is.
    invited = _create_contract(
        service,
        title="invited by outsider",
        rules=[],
        terms={"clauses": [{"text": "INVITE-ONLY"}]},
        kind="CUSTOM",
        parties=["user:alice", "user:bob"],
        required_signers=["user:alice", "user:bob"],
        creator="user:alice",
        activate=False,
    )
    service.invite_to_contract(contract_id=invited, invitee="user:carol2", actor_id="user:intruder")
    assert contract_readable_by("user:intruder", invited) is False
    assert explain_contract(invited, observer="user:intruder")["status"] == "denied"
    assert contract_readable_by("user:carol2", invited) is True
    assert explain_contract(invited, observer="user:carol2")["status"] == "ok"
    assert "INVITE-ONLY" in _blob(explain_contract(invited, observer="user:carol2"))

    # Unrelated player: generic denial identical to a missing contract.
    assert explain_contract(invited, observer="user:other") == explain_contract(
        str(uuid4()), observer="user:other"
    )
    assert explain_contract(invited, observer="user:other")["status"] == "denied"

    # Archive fallback (current contract row gone): standing is reconstructed
    # from lifecycle events only.  Invitees/signers/creator/parties remain
    # readable; historical terminated_by/invited_by actors remain denied.
    with get_connection() as conn:
        conn.execute(
            "DELETE FROM contracts WHERE contract_id IN (?, ?, ?)",
            (cid, terminated, invited),
        )
    assert explain_contract(cid, observer="user:alice")["status"] == "ok"
    assert explain_contract(cid, observer="user:bob")["status"] == "ok"
    assert explain_contract(cid, observer="user:carol")["status"] == "ok"
    assert explain_contract(cid, observer="user:intruder")["status"] == "denied"
    assert explain_contract(terminated, observer="user:alice")["status"] == "ok"
    assert explain_contract(terminated, observer="user:bob")["status"] == "ok"
    assert explain_contract(terminated, observer="user:intruder")["status"] == "denied"
    assert explain_contract(invited, observer="user:carol2")["status"] == "ok"
    assert explain_contract(invited, observer="user:intruder")["status"] == "denied"


# ---------------------------------------------------------------------------
# 7. Strict-auth HTTP /rule_events: token observer, redaction, order/count,
#    401/403, repeat/reconnect and compatibility mode.
# ---------------------------------------------------------------------------


def _http_create_rule_contract(
    env,
    *,
    title: str,
    condition,
    quantity,
    default_policy=None,
) -> str:
    terms = {
        "rules": [
            {
                "rule_id": "r1",
                "schedule": {"type": "once"},
                "condition": condition,
                "actions": {
                    "transfers": [
                        {
                            "from": HTTP_ALICE,
                            "to": HTTP_BOB,
                            "asset_type": "CASH",
                            "symbol": "CASH",
                            "quantity": quantity,
                        }
                    ]
                },
            }
        ]
    }
    if default_policy is not None:
        terms["default_policy"] = default_policy
    resp = env.client.post(
        "/contracts/create",
        headers=env.auth(HTTP_ALICE),
        json={
            "actor_id": HTTP_ALICE,
            "kind": "RULES",
            "title": title,
            "terms": terms,
            "parties": [HTTP_ALICE, HTTP_BOB],
            "required_signers": [HTTP_ALICE, HTTP_BOB],
            "trigger_policy": {
                "run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL_OR_SCHEDULED"}
            },
        },
    )
    assert resp.status_code == 200, resp.text
    cid = resp.json()["contract_id"]
    for actor in (HTTP_ALICE, HTTP_BOB):
        signed = env.client.post(
            f"/contracts/{cid}/sign", headers=env.auth(actor), json={"signer": actor}
        )
        assert signed.status_code == 200, signed.text
    activated = env.client.post(
        f"/contracts/{cid}/activate",
        headers=env.auth(HTTP_ALICE),
        json={"actor_id": HTTP_ALICE},
    )
    assert activated.status_code == 200, activated.text
    return cid


def _http_run_rules(env, cid: str) -> None:
    resp = env.client.post(
        f"/contracts/{cid}/run_rules",
        headers=env.auth(HTTP_ALICE),
        json={"actor_id": HTTP_ALICE},
    )
    assert resp.status_code == 200, resp.text


def test_rule_events_http_strict_auth_redacts_private_readings_and_availability(http_env, monkeypatch):
    env = http_env
    client = env.client
    condition = {"op": ">=", "left": {"var": "cash:user:alice"}, "right": 5000}

    # World/full-fill contract: ALICE has 13750, pays 1000 to BOB.
    cid_full = _http_create_rule_contract(
        env, title="http full fill", condition=condition, quantity=1000.0
    )
    _http_run_rules(env, cid_full)
    assert get_snapshot(HTTP_ALICE).cash == pytest.approx(12750.0)
    assert get_snapshot(HTTP_BOB).cash == pytest.approx(11000.0)

    # Defaulted contract: ALICE now has 12750, owes 20000 with min_fill_ratio 1.
    cid_def = _http_create_rule_contract(
        env,
        title="http default",
        condition={"op": ">=", "left": {"var": "cash:user:alice"}, "right": 1000},
        quantity=20000.0,
        default_policy={"params": {"min_fill_ratio": 1.0}},
    )
    _http_run_rules(env, cid_def)
    assert get_snapshot(HTTP_BOB).cash == pytest.approx(11000.0)

    # Unauthenticated and non-party requests are rejected by strict auth.
    no_token = client.get(f"/contracts/{cid_full}/rule_events", headers={"X-Room-Id": env.room})
    assert no_token.status_code == 401, no_token.text
    non_party = client.get(
        f"/contracts/{cid_full}/rule_events", headers=env.auth(HTTP_CAROL)
    )
    assert non_party.status_code == 403, non_party.text
    assert env.client.get(
        f"/contracts/{cid_full}/rule_events", headers=env.auth(HTTP_DAVE)
    ).status_code == 403

    before = _fingerprint()
    # Authorised payer sees real values.
    owner_resp = client.get(f"/contracts/{cid_full}/rule_events", headers=env.auth(HTTP_ALICE))
    assert owner_resp.status_code == 200, owner_resp.text
    owner_items = owner_resp.json()["items"]
    assert len(owner_items) == 1
    owner_payload = owner_items[0]["payload"]
    assert owner_payload["executed"] is True and owner_payload["evaluated"] is True
    assert owner_payload["condition_evidence"]["result"] is True
    assert owner_payload["condition_evidence"]["reads"][0]["value"] == pytest.approx(13750.0)
    owner_cmp = owner_payload["condition_evidence"]["comparisons"][0]
    assert owner_cmp["left_value"] == pytest.approx(13750.0)
    assert owner_cmp["right_value"] == 5000
    assert owner_cmp["result"] is True
    owner_avail = owner_payload["transfer_evidence"]["availability"][0]
    assert owner_avail["required"] == pytest.approx(1000.0)
    assert owner_avail["available"] == pytest.approx(13750.0)
    assert owner_avail["ratio"] == pytest.approx(13750.0 / 1000.0)
    assert owner_avail["reason"] == "ok"
    assert owner_payload["transfer_evidence"]["quantity_reads"][0]["quantity"] == pytest.approx(1000.0)
    assert owner_payload["transfer_evidence"]["fill_ratio"] == 1.0
    assert owner_payload["transfer_evidence"]["scaled_legs"][0]["quantity"] == pytest.approx(1000.0)

    # Recipient party sees the outcome but not ALICE's readings/availability.
    recipient_resp = client.get(f"/contracts/{cid_full}/rule_events", headers=env.auth(HTTP_BOB))
    assert recipient_resp.status_code == 200, recipient_resp.text
    recipient_items = recipient_resp.json()["items"]
    assert len(recipient_items) == 1
    assert [item["event_id"] for item in recipient_items] == [item["event_id"] for item in owner_items]
    payload = recipient_items[0]["payload"]
    assert payload["executed"] is True and payload["evaluated"] is True
    assert payload["condition_evidence"]["result"] is True
    assert payload["condition_evidence"]["reads"][0]["ref"] == "cash:user:alice"
    assert payload["condition_evidence"]["reads"][0]["value"] is None
    assert payload["condition_evidence"]["reads"][0]["value_status"] == "insufficient_permission"
    cmp = payload["condition_evidence"]["comparisons"][0]
    assert cmp["left_value"] is None
    assert cmp["right_value"] is None
    assert cmp["result"] is None
    assert cmp["permission"] == "insufficient_permission"
    te = payload["transfer_evidence"]
    assert te["quantity_reads"][0]["quantity"] == pytest.approx(1000.0)  # literal
    assert te["quantity_reads"][0]["reads"] == []
    avail = te["availability"][0]
    assert avail["from"] == "user:alice"
    assert avail["required"] == pytest.approx(1000.0)
    assert avail["available"] is None
    assert avail["ratio"] is None
    assert avail["reason"] == "insufficient_permission"
    assert avail["redacted"] is True
    assert te["fill_ratio"] == 1.0
    assert te["scaled_legs"][0]["quantity"] == pytest.approx(1000.0)
    assert "13750" not in _blob(payload)
    assert "insufficient_permission" in _blob(payload)
    assert _fingerprint() == before

    # Defaulted contract: redacted reason/shortfall for recipient, real for owner.
    owner_def = client.get(f"/contracts/{cid_def}/rule_events", headers=env.auth(HTTP_ALICE))
    assert owner_def.status_code == 200, owner_def.text
    owner_def_payload = owner_def.json()["items"][0]["payload"]
    owner_def_te = owner_def_payload["transfer_evidence"]
    assert owner_def_te["availability"][0]["available"] == pytest.approx(12750.0)
    assert owner_def_te["availability"][0]["reason"] == "insufficient_cash"
    assert owner_def_te["shortfall_by_from"]["user:alice"]["CASH:CASH"] == pytest.approx(20000.0)
    assert owner_def_te["raw_global_ratio"] == pytest.approx(12750.0 / 20000.0)
    assert owner_def_te["fill_ratio"] == 0.0
    assert "12750" in _blob(owner_def_payload)
    assert "insufficient_cash" in _blob(owner_def_payload)

    recipient_def = client.get(f"/contracts/{cid_def}/rule_events", headers=env.auth(HTTP_BOB))
    assert recipient_def.status_code == 200, recipient_def.text
    def_payload = recipient_def.json()["items"][0]["payload"]
    assert def_payload["executed"] is True
    assert def_payload["condition_evidence"]["result"] is True
    assert def_payload["condition_evidence"]["reads"][0]["value"] is None
    def_te = def_payload["transfer_evidence"]
    assert def_te["availability"][0]["required"] == pytest.approx(20000.0)
    assert def_te["availability"][0]["available"] is None
    assert def_te["availability"][0]["ratio"] is None
    assert def_te["availability"][0]["reason"] == "insufficient_permission"
    assert def_te["shortfall_by_from"]["user:alice"]["CASH:CASH"] is None
    assert def_te["shortfall_by_from_status"]["user:alice"] == "insufficient_permission"
    assert def_te["raw_global_ratio"] is None
    assert def_te["global_ratio"] is None
    assert def_te["fill_ratio"] == 0.0
    assert def_te["scaled_legs"] == []
    assert "12750" not in _blob(def_payload)
    assert "insufficient_cash" not in _blob(def_payload)
    assert "insufficient_permission" in _blob(def_payload)

    # Repeat read and reconnect give identical JSON; order/count stay stable.
    first_recipient = recipient_resp.json()
    second_resp = client.get(f"/contracts/{cid_full}/rule_events", headers=env.auth(HTTP_BOB))
    assert second_resp.status_code == 200
    assert second_resp.json() == first_recipient
    env.rebuild_client()
    after_reconnect = env.client.get(
        f"/contracts/{cid_full}/rule_events", headers=env.auth(HTTP_BOB)
    )
    assert after_reconnect.status_code == 200, after_reconnect.text
    assert after_reconnect.json() == first_recipient
    assert _fingerprint() == before

    # Same outcome, different withheld payer balance: ALICE now has 12750 and
    # still pays 1000 in full.  The recipient's HTTP payload is identical to
    # the first world's after identifier normalisation; the owner sees the real
    # availability (13750 vs 12750).
    cid_full2 = _http_create_rule_contract(
        env, title="http full fill second world", condition=condition, quantity=1000.0
    )
    _http_run_rules(env, cid_full2)
    assert get_snapshot(HTTP_ALICE).cash == pytest.approx(11750.0)
    second_world = env.client.get(
        f"/contracts/{cid_full2}/rule_events", headers=env.auth(HTTP_BOB)
    )
    assert second_world.status_code == 200, second_world.text
    second_world_payload = second_world.json()["items"][0]["payload"]
    assert _normalise(second_world_payload) == _normalise(first_recipient["items"][0]["payload"])
    assert len(second_world.json()["items"]) == 1
    assert "13750" not in _blob(second_world_payload)
    assert "12750" not in _blob(second_world_payload)
    first_owner_payload = owner_resp.json()["items"][0]["payload"]
    second_owner = env.client.get(
        f"/contracts/{cid_full2}/rule_events", headers=env.auth(HTTP_ALICE)
    )
    assert second_owner.status_code == 200, second_owner.text
    second_owner_payload = second_owner.json()["items"][0]["payload"]
    assert first_owner_payload["transfer_evidence"]["availability"][0]["available"] == pytest.approx(13750.0)
    assert second_owner_payload["transfer_evidence"]["availability"][0]["available"] == pytest.approx(12750.0)
    assert _normalise(first_owner_payload) != _normalise(second_owner_payload)

    # Compatibility mode (no auth middleware): no token still returns a
    # redacted payload instead of raw private account readings.
    monkeypatch.setenv("IF_AUTH_REQUIRED", "0")
    compat = env.client.get(f"/contracts/{cid_full}/rule_events", headers={"X-Room-Id": env.room})
    assert compat.status_code == 200, compat.text
    compat_items = compat.json()["items"]
    assert len(compat_items) == 1
    compat_payload = compat_items[0]["payload"]
    assert compat_payload["executed"] is True
    assert compat_payload["condition_evidence"]["result"] is True
    assert compat_payload["condition_evidence"]["reads"][0]["value"] is None
    assert compat_payload["condition_evidence"]["reads"][0]["value_status"] == "insufficient_permission"
    assert compat_payload["transfer_evidence"]["availability"][0]["available"] is None
    assert compat_payload["transfer_evidence"]["availability"][0]["reason"] == "insufficient_permission"
    assert compat_payload["transfer_evidence"]["scaled_legs"][0]["quantity"] == pytest.approx(1000.0)
    assert "13750" not in _blob(compat_payload)
    assert "insufficient_permission" in _blob(compat_payload)
