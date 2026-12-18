"""Design 18 E01/E02: authorized limited fact verification and evidence sources.

Real SQLite rooms, real ContractService / rights / ledger / news / company
services.  Every call is a server-internal read-only service call: observer
identity is passed explicitly by the test as the server-side authenticated
subject (no HTTP route is added).  No model or network is used.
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

from ifrontier.app import room_meta as room_meta_module
from ifrontier.infra.sqlite import db as sqlite_db
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import companies as companies_db
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot, spend_cash
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.services import company_facts, company_news, evidence_sources as ev
from ifrontier.services import rights as rights_service
from ifrontier.services.contracts import ContractService
from ifrontier.services.fact_verification import (
    FactQueryError,
    investigate,
    verify_account_payment,
    verify_asset_transfer,
    verify_company_registration,
    verify_contract_execution,
    verify_fact,
    verify_news_publication,
    verify_right_usage,
    verify_right_validity,
)
from ifrontier.services.news import NewsService

T0 = "2026-12-17T10:00:00+00:00"
T1 = "2026-12-17T11:00:00+00:00"
T2 = "2026-12-17T12:00:00+00:00"
T3 = "2026-12-17T13:00:00+00:00"
T4 = "2026-12-17T14:00:00+00:00"

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


class _Env:
    def __init__(self, base: Path, monkeypatch):
        self.base = base
        self.monkeypatch = monkeypatch
        self.rooms: list[str] = []

    def new_room(self, *, seed: bool = True) -> str:
        rid = f"fact-{uuid4().hex[:12]}"
        room_id_var.set(rid)
        init_schema()
        self.rooms.append(rid)
        if seed:
            for account_id, cash in (
                ("user:alice", 100000.0),
                ("user:bob", 100000.0),
                ("user:carol", 100000.0),
                ("user:dave", 100000.0),
                ("user:spender", 1000.0),
                ("user:issuer", 0.0),
                ("project:atlas", 100000.0),
            ):
                create_account(account_id, owner_type="project" if account_id.startswith("project:") else "user", initial_cash=cash)
            for user in ("user:alice", "user:bob", "user:carol", "user:dave", "user:rep", "public"):
                try:
                    news_db.create_user(user)
                except Exception:
                    pass
        return rid

    def set_now(self, iso: str) -> None:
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
    base = tmp_path / "fact-rooms"
    base.mkdir(parents=True, exist_ok=True)

    def _db_path(rid: str) -> Path:
        room_dir = base / rid
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    monkeypatch.setattr(sqlite_db, "_get_db_path", _db_path)
    monkeypatch.setattr(room_meta_module, "get_room_meta_path", lambda rid: base / f"{rid}-meta.json")
    monkeypatch.setattr(room_meta_module, "get_rooms_dir", lambda: base)
    monkeypatch.setattr(room_meta_module, "get_legacy_db_path", lambda: base / "legacy.db")
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "false")
    monkeypatch.setenv("IF_GAME_NOW_UTC", T0)
    monkeypatch.setenv("IF_AUTH_REQUIRED", "0")
    for key in (
        "IF_GAME_EPOCH_UTC", "IF_SECONDS_PER_GAME_DAY", "IF_GAME_TIME_SPEED_MULTIPLIER",
        "IF_TRADING_RATIO", "IF_CLOSING_BUFFER_RATIO", "IF_HOLIDAY_EVERY_DAYS",
        "IF_HOLIDAY_LENGTH_DAYS", "IF_GAME_TIME_PAUSED", "IF_GAME_CLOCK_ANCHOR_REAL_UTC",
        "IF_GAME_CLOCK_ANCHOR_LOGICAL_UTC", "IF_GAME_CLOCK_ANCHOR_SPEED_MULTIPLIER",
    ):
        monkeypatch.delenv(key, raising=False)
    state = _Env(base, monkeypatch)
    try:
        yield state
    finally:
        for rid in state.rooms:
            close_connection(rid)
        room_id_var.set("default")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _service() -> ContractService:
    return ContractService(SqliteEventStore())


def _transfer(frm: str, to: str, qty, *, asset_type: str = "CASH", symbol: str = "CASH") -> dict:
    return {"from": frm, "to": to, "asset_type": asset_type, "symbol": symbol, "quantity": qty}


def _rule(rule_id: str, transfers: list[dict], *, condition=True, schedule=None) -> dict:
    return {"rule_id": rule_id, "schedule": schedule or {"type": "once"}, "condition": condition, "actions": {"transfers": transfers}}


def _create_contract(
    service: ContractService, *, title: str, rules: list[dict] | None = None, parties, required_signers,
    creator: str, terms: dict | None = None, signers=None, activate: bool = True, default_policy=None,
) -> str:
    if terms is None:
        terms = {"rules": list(rules or [])}
        if default_policy is not None:
            terms["default_policy"] = default_policy
    cid = service.create_contract(
        kind="CUSTOM", title=title, terms=terms, parties=list(parties),
        required_signers=list(required_signers), actor_id=creator,
    )
    for signer in (signers if signers is not None else required_signers):
        service.sign_contract(contract_id=cid, signer=signer)
    if activate:
        service.activate_contract(contract_id=cid, actor_id=creator)
    return cid


def _json_safe(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _blob(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, sort_keys=True)


def _leaks_amount(result: dict, amount: int = 700) -> bool:
    """True when a serialized result exposes ``amount`` as a standalone value.

    Opaque UUIDs/digests are stripped first: a random hex token containing
    ``700`` is not a leaked payment amount, but an unstructured ``700`` in a
    message or a numeric field still is.
    """

    text = _blob(result)
    text = re.sub(
        r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}", " ", text
    )
    text = re.sub(r"\b[0-9a-fA-F]{16,}\b", " ", text)
    return bool(
        re.search(
            rf"(?<![0-9A-Za-z]){re.escape(str(amount))}(?:\.0+)?(?![0-9A-Za-z])",
            text,
        )
    )


def _normalise(value):
    if isinstance(value, dict):
        return {
            k: _normalise(v)
            for k, v in value.items()
            if k not in {"query_id", "as_of", "observed_at", "acquired_at", "disclosed_at", "occurred_at", "created_at"}
        }
    if isinstance(value, list):
        return [_normalise(v) for v in value]
    if isinstance(value, str):
        return UUID_RE.sub("<id>", value)
    return value


def _fingerprint() -> dict:
    conn = get_connection()
    out: dict[str, list[tuple]] = {}
    for table in (
        "accounts", "positions", "ledger_entries", "contracts", "events", "rights",
        "right_events", "news", "news_deliveries", "news_ownership", "company_history",
        "company_facts", "company_disclosures", "game_meta",
    ):
        try:
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
        except Exception:
            rows = []
        out[table] = sorted(tuple(str(v) for v in tuple(row)) for row in rows)
    return out


def _seed_equity(account_ids, symbol: str, quantity: float) -> None:
    conn = get_connection()
    with conn:
        for account_id in account_ids:
            conn.execute(
                "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?) "
                "ON CONFLICT(account_id, symbol) DO UPDATE SET quantity = excluded.quantity",
                (account_id, symbol, quantity),
            )


def _issue_right(holder: str = "user:alice", credential_id: str = "right:slot-1", *, expires_at: str = T4, now: str = T0) -> None:
    rights_service.issue_credential(
        credential_id=credential_id, kind="SHIPPING_SLOT", issuer_id="user:issuer",
        holder_id=holder, subject_id="voyage:1", event_id=f"issue:{credential_id}",
        expires_at=_dt(expires_at), now=now,
    )


def _setup_company(symbol: str = "AAA") -> None:
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO securities(symbol, sector, status, seed_price) VALUES (?, 'TEST', 'TRADABLE', 10.0)",
            (symbol,),
        )


# ---------------------------------------------------------------------------
# 1. Contract execution: ledger-backed performance, rule-vs-paid, status/runs
# ---------------------------------------------------------------------------


def test_contract_execution_distinguishes_actual_payment_rule_run_and_status(env):
    room = env.new_room()
    env.set_now(T0)

    # C1: real execution and actual payment at T1.
    env.set_now(T1)
    svc = _service()
    c1 = _create_contract(
        svc, title="paid contract",
        rules=[_rule("r_pay", [_transfer("user:alice", "user:bob", 500.0)])],
        parties=["user:alice", "user:bob"], required_signers=["user:alice", "user:bob"], creator="user:alice",
    )
    svc.run_rules(contract_id=c1, actor_id="user:alice")
    assert get_snapshot("user:alice").cash == pytest.approx(99500.0)
    assert get_snapshot("user:bob").cash == pytest.approx(100500.0)

    # C2: rule executes but the transfer is scaled to zero (actual paid = 0).
    c2 = _create_contract(
        svc, title="zero paid contract",
        rules=[_rule("r_zero", [_transfer("user:alice", "user:bob", 400000.0)])],
        parties=["user:alice", "user:bob"], required_signers=["user:alice", "user:bob"], creator="user:alice",
        default_policy={"params": {"min_fill_ratio": 1.0}},
    )
    svc.run_rules(contract_id=c2, actor_id="user:alice")

    # C3: forged status/runs without any execution event or ledger entry.
    env.set_now(T2)
    c3 = _create_contract(
        svc, title="forged settled",
        rules=[_rule("r_forged", [_transfer("user:alice", "user:bob", 100.0)])],
        parties=["user:alice", "user:bob"], required_signers=["user:alice", "user:bob"], creator="user:alice",
    )
    conn = get_connection()
    with conn:
        conn.execute(
            "UPDATE contracts SET status='SETTLED', rule_state_json=? WHERE contract_id=?",
            (json.dumps({"r_forged": {"runs": 1}}), c3),
        )

    # --- party view: positive with actual ledger legs and settlement provenance.
    paid = verify_contract_execution("user:alice", contract_id=c1, period={"from": T1, "to": T2}, as_of=T2)
    _json_safe(paid)
    assert paid["fact_type"] == "contract_execution"
    assert paid["status"] == "CONFIRMED" and paid["outcome"]["occurred"] is True
    assert paid["period"]["from"] == T1 and paid["period"]["to"] == T2 and paid["period"]["bounds"] == "half_open"
    assert paid["as_of"] == T2 and paid["query_id"].startswith("fv_")
    assert paid["object"] == {"contract_id": c1, "claim": "actual_performance", "via_contract_id": None}
    assert paid["detail"]["actual_payment_in_period"] is True
    assert paid["detail"]["rule_executed_in_period"] is True
    settlement = paid["detail"]["settlements"][0]
    assert settlement["actual_paid"] is True and settlement["cash_total"] == pytest.approx(500.0)
    assert settlement["legs"] == [
        {"from": "user:alice", "to": "user:bob", "asset_type": "CASH", "symbol": "CASH", "quantity": 500.0, "unpaired": False}
    ]
    assert settlement["occurred_at"] == T1
    assert paid["provenance"][0]["source_type"] == "contract_settlement"
    assert paid["provenance"][0]["occurred_at"] == T1
    assert paid["provenance"][0]["authorization_scope"] == "contract_party"
    assert paid["coverage"]["complete"] is True and paid["coverage"]["scope"] == "contract_execution"
    # No raw private reads/availability/shortfall evidence is exposed by this fact result.
    paid_detail_blob = _blob({"detail": paid["detail"], "provenance": paid["provenance"]})
    assert "condition_evidence" not in paid_detail_blob and "availability" not in paid_detail_blob and "shortfall" not in paid_detail_blob
    assert "100000" not in _blob(paid["detail"]) and "100000" not in _blob(paid["provenance"])
    # Contract party (payee) also sees the result and actual payment.
    payee = verify_contract_execution("user:bob", contract_id=c1, period={"from": T1, "to": T2}, as_of=T2)
    assert payee["status"] == "CONFIRMED" and payee["detail"]["settlements"][0]["cash_total"] == pytest.approx(500.0)

    # --- half-open boundary and knowledge cutoff.
    before = verify_contract_execution("user:alice", contract_id=c1, period={"from": T0, "to": T1}, as_of=T2)
    assert before["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    assert before["outcome"] == {"occurred": False, "claim_true": False, "determination": "negative"}
    assert before["coverage"]["complete"] is True
    at_cutoff_before = verify_contract_execution("user:alice", contract_id=c1, as_of=T0)
    assert at_cutoff_before["status"] == "NOT_YET_DUE"
    assert at_cutoff_before["reason_code"] in {"contract_not_active_by_as_of", "period_not_elapsed"}
    assert at_cutoff_before["outcome"]["occurred"] is False

    # --- zero-paid rule: rule_executed is confirmed but actual payment is not.
    zero_paid = verify_contract_execution("user:alice", contract_id=c2, period={"from": T1, "to": T2}, as_of=T2)
    assert zero_paid["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    assert zero_paid["outcome"]["occurred"] is False
    assert zero_paid["detail"]["rule_executed_in_period"] is True
    assert zero_paid["detail"]["actual_payment_in_period"] is False
    zs = zero_paid["detail"]["settlements"][0]
    assert zs["actual_paid"] is False and zs["zero_paid_verified"] is True
    assert zs["legs"] == [] and zs["cash_total"] == 0.0
    rule_only = verify_contract_execution(
        "user:alice", contract_id=c2, claim="rule_executed", period={"from": T1, "to": T2}, as_of=T2
    )
    assert rule_only["status"] == "CONFIRMED" and rule_only["outcome"]["occurred"] is True
    assert rule_only["detail"]["actual_payment_in_period"] is False

    # --- forged SETTLED / runs=1 is not proof of actual performance.
    forged = verify_contract_execution("user:alice", contract_id=c3, period={"from": T1, "to": T2}, as_of=T2)
    assert forged["status"] == "INSUFFICIENT_EVIDENCE"
    assert forged["outcome"]["occurred"] is None
    assert "terminal_status_without_settlement_event" in forged["coverage"]["gaps"]
    assert "runs_without_executed_rule_event" in forged["coverage"]["gaps"]
    assert forged["provenance"] == []

    # --- unelapsed period.
    pending = verify_contract_execution("user:alice", contract_id=c1, period={"from": T1, "to": T3}, as_of=T2)
    assert pending["status"] == "CONFIRMED"  # occurrence already confirmed inside partial window

    # --- unauthorized and nonexistent contract produce the same generic denial.
    other = verify_contract_execution("user:carol", contract_id=c1, as_of=T2)
    missing = verify_contract_execution("user:carol", contract_id=str(uuid4()), as_of=T2)
    assert other["status"] == missing["status"] == "UNAUTHORIZED"
    assert other["provenance"] == missing["provenance"] == []
    assert other["detail"] == missing["detail"] == {"withheld": True}
    assert _normalise({k: v for k, v in other.items() if k != "object"}) == _normalise({k: v for k, v in missing.items() if k != "object"})
    assert "500" not in _blob(other) and "user:alice" not in _blob(other) and "user:bob" not in _blob(other)
    # Same generic denial with a wrong reference contract that does not reference c1.
    no_ref = _create_contract(
        svc, title="unrelated contract",
        rules=[_rule("r_unrelated", [_transfer("user:carol", "user:dave", 10.0)])],
        parties=["user:carol", "user:dave"], required_signers=["user:carol", "user:dave"], creator="user:carol",
    )
    assert verify_contract_execution("user:carol", contract_id=c1, via_contract_id=no_ref, as_of=T2)["status"] == "UNAUTHORIZED"

    # --- authorized reference:pped result-only view (no counterparties/amounts).
    ref = _create_contract(
        svc, title="referencing contract",
        rules=[_rule("r_ref", [_transfer("user:carol", "user:dave", 10.0)],
                     condition={"op": "==", "left": {"var": f"contract.status:{c1}"}, "right": "SETTLED"})],
        parties=["user:carol", "user:dave"], required_signers=["user:carol", "user:dave"], creator="user:carol",
    )
    reference = verify_contract_execution("user:carol", contract_id=c1, via_contract_id=ref, period={"from": T1, "to": T2}, as_of=T2)
    assert reference["status"] == "CONFIRMED"
    assert reference["outcome"]["occurred"] is True
    assert reference["detail"]["redacted"] is True
    assert reference["detail"]["actual_payment_in_period"] is True
    assert reference["provenance"][0]["source_id"] is None
    assert reference["provenance"][0]["authorization_scope"] == "authorized_reference"
    assert reference["provenance"][0]["visibility"] == "restricted_reference"
    ref_blob = _blob({"detail": reference["detail"], "provenance": reference["provenance"], "coverage": reference["coverage"]})
    for secret in ("500", "user:alice", "user:bob", "settlement_event_id", "cash_total"):
        assert secret not in ref_blob

    # --- invalid target / claim validation.
    with pytest.raises(FactQueryError):
        verify_contract_execution("user:alice", contract_id="", as_of=T2)
    with pytest.raises(FactQueryError):
        verify_contract_execution("user:alice", contract_id=c1, claim="settled", as_of=T2)

    # --- verify_fact dispatcher uses the same result.
    dispatched = verify_fact("contract_execution", "user:alice", {"contract_id": c1, "claim": "actual_performance"},
                             period={"from": T1, "to": T2}, as_of=T2)
    assert dispatched["status"] == "CONFIRMED" and dispatched["query_id"] == paid["query_id"]


# ---------------------------------------------------------------------------
# 2. Account payment: CASH ledger, owner statement, contract-scoped third party
# ---------------------------------------------------------------------------


def test_account_payment_and_third_party_result_only_scope(env):
    room = env.new_room()
    env.set_now(T1)
    svc = _service()
    cpay = _create_contract(
        svc, title="alice pays bob with carol reading",
        rules=[_rule("r_pay", [_transfer("user:alice", "user:bob", 700.0)])],
        parties=["user:alice", "user:bob", "user:carol"],
        required_signers=["user:alice", "user:bob"], creator="user:alice",
    )
    svc.run_rules(contract_id=cpay, actor_id="user:alice")

    # Owner sees the real ledger payment and payee.
    paid = verify_account_payment("user:alice", account_id="user:alice", period={"from": T1, "to": T2}, as_of=T2)
    _json_safe(paid)
    assert paid["status"] == "CONFIRMED" and paid["outcome"]["occurred"] is True
    assert paid["detail"]["count"] == 1
    assert paid["detail"]["payments"][0]["amount"] == pytest.approx(700.0)
    assert paid["detail"]["payments"][0]["to_accounts"] == ["user:bob"]
    assert paid["provenance"][0]["source_type"] == "ledger_payment"
    assert paid["provenance"][0]["occurred_at"] == T1
    assert paid["provenance"][0]["authorization_scope"] == "account_owner"
    assert paid["coverage"]["scope"] == "room_ledger" and paid["coverage"]["complete"] is True
    assert "opening balances" in " ".join(paid["coverage"]["notes"])

    # Owner with a different to-filter / clean negative.
    to_carol = verify_account_payment("user:alice", account_id="user:alice", to_account="user:carol", period={"from": T1, "to": T2}, as_of=T2)
    assert to_carol["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    assert to_carol["outcome"]["occurred"] is False
    bob_no_payment = verify_account_payment("user:bob", account_id="user:bob", period={"from": T1, "to": T2}, as_of=T2)
    assert bob_no_payment["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    assert bob_no_payment["coverage"]["complete"] is True

    # Half-open period excludes the T1 payment.
    before = verify_account_payment("user:alice", account_id="user:alice", period={"from": T0, "to": T1}, as_of=T2)
    assert before["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    # Unelapsed period with no occurrence so far: not yet due (an already-observed
    # occurrence inside a partial window is still CONFIRMED).
    not_due = verify_account_payment("user:bob", account_id="user:bob", period={"from": T1, "to": T3}, as_of=T2)
    assert not_due["status"] == "NOT_YET_DUE" and not_due["outcome"]["occurred"] is None
    partial_positive = verify_account_payment("user:alice", account_id="user:alice", period={"from": T1, "to": T3}, as_of=T2)
    assert partial_positive["status"] == "CONFIRMED"

    # Unauthorized third party: generic denial identical to a nonexistent account.
    denied = verify_account_payment("user:carol", account_id="user:alice", as_of=T2)
    missing = verify_account_payment("user:carol", account_id="user:ghost", as_of=T2)
    assert denied["status"] == missing["status"] == "UNAUTHORIZED"
    assert _normalise({k: v for k, v in denied.items() if k != "object"}) == _normalise({k: v for k, v in missing.items() if k != "object"})
    assert not _leaks_amount(denied) and "user:bob" not in _blob(denied) and "user:alice" not in _blob(denied["provenance"])

    # Third-party verification scoped to a readable contract: result-only.
    scoped = verify_account_payment("user:carol", account_id="user:alice", contract_id=cpay, period={"from": T1, "to": T2}, as_of=T2)
    assert scoped["status"] == "CONFIRMED" and scoped["outcome"]["occurred"] is True
    assert scoped["detail"]["paid"] is True and scoped["detail"]["redacted"]
    assert not _leaks_amount(scoped["detail"]) and "user:bob" not in _blob(scoped["detail"])
    assert not _leaks_amount(scoped["provenance"])
    assert scoped["provenance"][0]["source_id"] is None
    assert scoped["provenance"][0]["details"] == {"paid": True}
    # Contract-scoped negative for another account (carol asks about bob under cpay).
    scoped_neg = verify_account_payment("user:carol", account_id="user:bob", contract_id=cpay, period={"from": T1, "to": T2}, as_of=T2)
    assert scoped_neg["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    assert scoped_neg["detail"]["paid"] is False
    # Bob is a party but not the payer: payer-owner scoping does not apply; still result-only.
    scoped_bob = verify_account_payment("user:bob", account_id="user:alice", contract_id=cpay, period={"from": T1, "to": T2}, as_of=T2)
    assert scoped_bob["status"] == "CONFIRMED" and scoped_bob["detail"]["redacted"]
    # Unreadable contract: generic denial, same as a nonexistent contract.
    other_c = _create_contract(
        svc, title="private other contract",
        rules=[_rule("r_other", [_transfer("user:dave", "user:bob", 10.0)])],
        parties=["user:dave", "user:bob"], required_signers=["user:dave", "user:bob"], creator="user:dave",
    )
    bad_scope = verify_account_payment("user:carol", account_id="user:alice", contract_id=other_c, as_of=T2)
    missing_scope = verify_account_payment("user:carol", account_id="user:alice", contract_id=str(uuid4()), as_of=T2)
    assert bad_scope["status"] == missing_scope["status"] == "UNAUTHORIZED"
    assert _normalise({k: v for k, v in bad_scope.items() if k != "object"}) == _normalise({k: v for k, v in missing_scope.items() if k != "object"})

    # Single-entry CASH spend: its logical time is unresolved, so negative claims degrade.
    spend_cash(account_id="user:alice", amount=50.0, event_id="unlinked-spend-1")
    unresolved = verify_account_payment("user:alice", account_id="user:alice", to_account="user:carol", period={"from": T1, "to": T2}, as_of=T2)
    assert unresolved["status"] == "INSUFFICIENT_EVIDENCE"
    assert "ledger_logical_time_unresolved" in unresolved["coverage"]["gaps"]
    # A known positive still confirms even when an unrelated ledger row is unresolved.
    still = verify_account_payment("user:alice", account_id="user:alice", to_account="user:bob", period={"from": T1, "to": T2}, as_of=T2)
    assert still["status"] == "CONFIRMED"
    # A spend-only account cannot prove a negative (or confirm) without logical timing.
    env.set_now(T2)
    clean = env.new_room()
    env.set_now(T1)
    spend_cash(account_id="user:spender", amount=25.0, event_id="unlinked-spend-2")
    only_spend = verify_account_payment("user:spender", account_id="user:spender", as_of=T2)
    assert only_spend["status"] == "INSUFFICIENT_EVIDENCE"
    assert only_spend["provenance"] == []


# ---------------------------------------------------------------------------
# 3. Asset transfers: RIGHT registry, EQUITY/CASH ledger, half-open volumes
# ---------------------------------------------------------------------------


def test_asset_transfer_right_registry_permissions_and_validity_usage(env):
    room = env.new_room()
    env.set_now(T0)
    _issue_right(holder="user:alice", credential_id="right:slot-1", expires_at=T4, now=T0)
    # Move at T1; current holder becomes bob (permission follows current holder/issuer).
    rights_service.transfer_credential(
        credential_id="right:slot-1", from_holder="user:alice", to_holder="user:bob",
        expected_version=1, event_id="xfer:slot-1", now=T1,
    )
    env.set_now(T2)

    # Current holder bob sees the registered transfer in [T1,T2).
    as_holder = verify_asset_transfer(
        "user:bob", asset_type="RIGHT", symbol="right:slot-1", period={"from": T1, "to": T2}, as_of=T2
    )
    _json_safe(as_holder)
    assert as_holder["status"] == "CONFIRMED" and as_holder["outcome"]["occurred"] is True
    assert as_holder["detail"]["count"] == 1
    assert as_holder["detail"]["transfers"][0]["from_holder"] == "user:alice"
    assert as_holder["detail"]["transfers"][0]["to_holder"] == "user:bob"
    assert as_holder["detail"]["transfers"][0]["version"] == 2
    assert as_holder["detail"]["transfers"][0]["occurred_at"] == T1
    assert as_holder["provenance"][0]["source_type"] == "right_event"
    assert as_holder["provenance"][0]["occurred_at"] == T1
    assert as_holder["coverage"]["complete"] is True and as_holder["coverage"]["scope"] == "rights_registry"
    # Issuer also sees full history.
    issuer_view = verify_asset_transfer("user:issuer", asset_type="RIGHT", symbol="right:slot-1", as_of=T2)
    assert issuer_view["status"] == "CONFIRMED"
    # Former holder alice is no longer authorized under current permission.
    assert verify_asset_transfer("user:alice", asset_type="RIGHT", symbol="right:slot-1", as_of=T2)["status"] == "UNAUTHORIZED"
    # Unauthorized and nonexistent credential are indistinguishable.
    missing_right = verify_asset_transfer("user:carol", asset_type="RIGHT", symbol="right:ghost", as_of=T2)
    unauth = verify_asset_transfer("user:carol", asset_type="RIGHT", symbol="right:slot-1", as_of=T2)
    assert unauth["status"] == missing_right["status"] == "UNAUTHORIZED"
    assert _normalise({k: v for k, v in unauth.items() if k != "object"}) == _normalise({k: v for k, v in missing_right.items() if k != "object"})

    # Half-open [T0,T1) has no transfer; [T1,T2) has it; not-due window.
    none_before = verify_asset_transfer("user:bob", asset_type="RIGHT", symbol="right:slot-1", period={"from": T0, "to": T1}, as_of=T2)
    assert none_before["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE" and none_before["outcome"]["occurred"] is False
    pending = verify_asset_transfer("user:bob", asset_type="RIGHT", symbol="right:slot-1", period={"from": T1, "to": T3}, as_of=T2)
    assert pending["status"] == "CONFIRMED"  # already occurred within partial window
    pending_none = verify_asset_transfer("user:bob", asset_type="RIGHT", symbol="right:slot-1", period={"from": T2, "to": T3}, as_of=T2)
    assert pending_none["status"] == "NOT_YET_DUE" and pending_none["outcome"]["occurred"] is None

    # RIGHT validity via registry replay; expiry is computed without writing lazy events.
    # Add a second credential without an expiry to test validity before/after USED.
    rights_service.issue_credential(
        credential_id="right:slot-2", kind="SHIPPING_SLOT", issuer_id="user:issuer",
        holder_id="user:bob", subject_id="voyage:2", event_id="issue:slot-2", now=T0,
    )
    before_use = verify_right_validity("user:bob", credential_id="right:slot-2", as_of=T1)
    assert before_use["status"] == "CONFIRMED" and before_use["outcome"]["claim_true"] is True
    assert before_use["detail"]["valid"] is True and before_use["detail"]["status_at_as_of"] == "ACTIVE"
    # Bob's slot-1 is expired at T4; querying at T4 must not create lazy expiry rows.
    fingerprint_before = _fingerprint()
    expired = verify_right_validity("user:bob", credential_id="right:slot-1", as_of=T4)
    assert expired["status"] == "CONFIRMED_NOT_VALID" and expired["outcome"]["claim_true"] is False
    assert expired["detail"]["reason"] == "EXPIRED" and expired["reason_code"] is None
    assert _fingerprint() == fingerprint_before
    # Missing usage: registry history is authoritative -> confirmed not occurred; no USED row alone.
    usage_none = verify_right_usage("user:bob", credential_id="right:slot-2", period={"from": T1, "to": T3}, as_of=T3)
    assert usage_none["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    assert usage_none["outcome"]["occurred"] is False
    # Consume at T2: a real USED event.
    env.set_now(T2)
    rights_service.consume_credential(
        credential_id="right:slot-2", holder_id="user:bob", expected_version=1,
        event_id="use:slot-2", now=T2,
    )
    env.set_now(T3)
    used = verify_right_usage("user:bob", credential_id="right:slot-2", period={"from": T2, "to": T3}, as_of=T3)
    assert used["status"] == "CONFIRMED" and used["outcome"]["occurred"] is True
    assert used["detail"]["usages"][0]["occurred_at"] == T2
    assert used["provenance"][0]["source_type"] == "right_event"
    # Half-open [T1,T2) does not include the T2 USED event.
    used_excluded = verify_right_usage("user:bob", credential_id="right:slot-2", period={"from": T1, "to": T2}, as_of=T3)
    assert used_excluded["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    # Knowledge cutoff: before the consume, old view saw valid; after, USED is invalid.
    old_view = verify_right_validity("user:bob", credential_id="right:slot-2", as_of=T1)
    assert old_view["detail"]["valid"] is True and old_view["detail"]["status_at_as_of"] == "ACTIVE"
    new_view = verify_right_validity("user:bob", credential_id="right:slot-2", as_of=T3)
    assert new_view["status"] == "CONFIRMED_NOT_VALID" and new_view["detail"]["reason"] == "USED"
    assert new_view["detail"]["used_at"] == T2

    # Contract reference: a readable party referencing the credential gets result-only view.
    ref = _create_contract(
        _service(), title="right referencing contract",
        terms={"transfers": [_transfer("user:bob", "user:carol", 1, asset_type="RIGHT", symbol="right:slot-2")]},
        parties=["user:bob", "user:carol"], required_signers=["user:bob", "user:carol"], creator="user:bob",
    )
    ref_validity = verify_right_validity("user:carol", credential_id="right:slot-2", via_contract_id=ref, as_of=T1)
    assert ref_validity["status"] == "CONFIRMED" and ref_validity["detail"]["valid"] is True
    assert ref_validity["detail"]["redacted"]
    ref_blob = _blob({"detail": ref_validity["detail"], "provenance": ref_validity["provenance"]})
    assert "user:bob" not in ref_blob and "user:issuer" not in ref_blob and "voyage:2" not in ref_blob
    assert verify_right_validity("user:carol", credential_id="right:slot-2", as_of=T1)["status"] == "UNAUTHORIZED"
    # A referenced but missing credential is RECORD_UNAVAILABLE, while direct probing stays UNAUTHORIZED.
    missing_ref = _create_contract(
        _service(), title="missing right reference",
        terms={"transfers": [_transfer("user:bob", "user:carol", 1, asset_type="RIGHT", symbol="right:missing")]},
        parties=["user:bob", "user:carol"], required_signers=["user:bob", "user:carol"], creator="user:bob", activate=False,
    )
    assert verify_right_usage("user:carol", credential_id="right:missing", via_contract_id=missing_ref, as_of=T3)["status"] == "RECORD_UNAVAILABLE"
    assert verify_right_usage("user:carol", credential_id="right:missing", as_of=T3)["status"] == "UNAUTHORIZED"


def test_asset_transfer_equity_and_cash_ledger_views(env):
    room = env.new_room()
    env.set_now(T0)
    _seed_equity(["user:alice", "user:bob", "user:carol"], "AAA", 10.0)
    env.set_now(T1)
    svc = _service()
    eq_contract = _create_contract(
        svc, title="sell equity",
        rules=[_rule("r_eq", [_transfer("user:alice", "user:bob", 3.0, asset_type="EQUITY", symbol="AAA")])],
        parties=["user:alice", "user:bob"], required_signers=["user:alice", "user:bob"], creator="user:alice",
    )
    svc.run_rules(contract_id=eq_contract, actor_id="user:alice")
    cash_contract = _create_contract(
        svc, title="pay cash",
        rules=[_rule("r_cash", [_transfer("user:alice", "user:bob", 250.0)])],
        parties=["user:alice", "user:bob"], required_signers=["user:alice", "user:bob"], creator="user:alice",
    )
    svc.run_rules(contract_id=cash_contract, actor_id="user:alice")
    env.set_now(T2)

    # EQUITY: payer alice authorized; counterparty bob not authorized -> amount visible, counterparty withheld.
    eq = verify_asset_transfer(
        "user:alice", asset_type="EQUITY", symbol="AAA", from_account="user:alice", to_account="user:bob",
        period={"from": T1, "to": T2}, as_of=T2,
    )
    _json_safe(eq)
    assert eq["status"] == "CONFIRMED" and eq["outcome"]["occurred"] is True
    assert eq["detail"]["transfers"][0]["quantity"] == pytest.approx(3.0)
    assert eq["detail"]["transfers"][0]["from"] == "user:alice"
    assert eq["detail"]["transfers"][0]["to"] is None and eq["detail"]["transfers"][0]["counterparty_withheld"] is True
    assert eq["detail"]["redacted"] is True
    # Recipient bob sees receipt (to=bob, amount) but sender is withheld.
    eq_recv = verify_asset_transfer(
        "user:bob", asset_type="EQUITY", symbol="AAA", to_account="user:bob",
        period={"from": T1, "to": T2}, as_of=T2,
    )
    assert eq_recv["status"] == "CONFIRMED"
    assert eq_recv["detail"]["view"] == "recipient_side_only"
    assert eq_recv["detail"]["transfers"][0]["to"] == "user:bob"
    assert eq_recv["detail"]["transfers"][0]["from"] is None
    assert eq_recv["detail"]["transfers"][0]["counterparty_withheld"] is True
    # Recipient-only negative is only CHECKED_NOT_FOUND (payer side not observable).
    eq_recv_neg = verify_asset_transfer(
        "user:bob", asset_type="EQUITY", symbol="AAA", from_account="user:carol", to_account="user:bob",
        period={"from": T0, "to": T1}, as_of=T2,
    )
    assert eq_recv_neg["status"] == "CHECKED_NOT_FOUND"
    assert "payer_side_not_observable" in eq_recv_neg["coverage"]["gaps"]
    # Payer-side negative to carol is confirmed negative: ledger pairs show it went to bob, no single-entry anomaly.
    eq_neg = verify_asset_transfer(
        "user:alice", asset_type="EQUITY", symbol="AAA", from_account="user:alice", to_account="user:carol",
        period={"from": T1, "to": T2}, as_of=T2,
    )
    assert eq_neg["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE" and eq_neg["outcome"]["occurred"] is False
    # Unauthorized and nonexistent accounts are indistinguishable.
    eq_denied = verify_asset_transfer("user:carol", asset_type="EQUITY", symbol="AAA", from_account="user:alice", as_of=T2)
    eq_missing = verify_asset_transfer("user:carol", asset_type="EQUITY", symbol="AAA", from_account="user:ghost", as_of=T2)
    assert eq_denied["status"] == eq_missing["status"] == "UNAUTHORIZED"
    assert _normalise({k: v for k, v in eq_denied.items() if k != "object"}) == _normalise({k: v for k, v in eq_missing.items() if k != "object"})
    assert "250" not in _blob(eq_denied) and "user:bob" not in _blob(eq_denied)

    # CASH: payer-side negative excludes the earlier T1 transfer; to=bob positive.
    cash = verify_asset_transfer(
        "user:alice", asset_type="CASH", symbol="CASH", from_account="user:alice", to_account="user:bob",
        period={"from": T1, "to": T2}, as_of=T2,
    )
    assert cash["status"] == "CONFIRMED" and cash["detail"]["total_quantity"] == pytest.approx(250.0)
    cash_before = verify_asset_transfer(
        "user:alice", asset_type="CASH", symbol="CASH", from_account="user:alice", to_account="user:bob",
        period={"from": T0, "to": T1}, as_of=T2,
    )
    assert cash_before["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    assert verify_asset_transfer("user:alice", asset_type="CASH", symbol="CASH", from_account="user:alice", as_of=T2)["status"] == "CONFIRMED"

    # Single-entry cash spend has no logical event time: negative specifics degrade.
    spend_cash(account_id="user:alice", amount=40.0, event_id="unlinked-spend-3")
    degraded = verify_asset_transfer(
        "user:alice", asset_type="CASH", symbol="CASH", from_account="user:alice", to_account="user:carol",
        period={"from": T1, "to": T2}, as_of=T2,
    )
    assert degraded["status"] == "INSUFFICIENT_EVIDENCE"
    assert "ledger_logical_time_unresolved" in degraded["coverage"]["gaps"]
    assert verify_fact("no_such_fact", "user:alice", {"x": 1}, as_of=T2)["status"] == "UNSUPPORTED_FACT_TYPE"


# ---------------------------------------------------------------------------
# 4. News publication: broadcast only, private delivery, dedupe/versions
# ---------------------------------------------------------------------------


def test_news_publication_private_vs_public_source_dedupe_and_versions(env):
    room = env.new_room()
    env.set_now(T0)
    svc = NewsService(SqliteEventStore())
    card_id, _ = svc.create_card(
        kind="LEAK", image_anchor_id=None, image_uri=None, truth_payload={"secret": "x"},
        symbols=["AAA"], tags=["leak"], actor_id="user:rep", now=T0,
    )
    original, _ = svc.emit_variant(card_id=card_id, author_id="user:rep", text="original text", parent_variant_id=None, now=T0)
    svc.deliver_variant(
        variant_id=original, to_player_id="user:alice", from_actor_id="user:rep",
        visibility_level="PRIVATE", delivery_reason="PRIVATE_BRIEF", now=T0,
    )

    # Private delivery is NOT public; recipient can see their own private receipt.
    private_view = verify_news_publication("user:alice", variant_id=original, as_of=T0)
    _json_safe(private_view)
    assert private_view["status"] == "CHECKED_NOT_FOUND"
    assert private_view["outcome"]["occurred"] is None
    assert private_view["detail"]["public"] is False
    assert private_view["detail"]["private_delivery_to_observer"] is True
    assert private_view["provenance"][0]["visibility"] == "private"
    assert private_view["provenance"][0]["source_type"] == "news_original"
    assert private_view["provenance"][0]["source_id"] == card_id
    # Unrelated player cannot probe the private message; same generic denial as a missing one.
    unauth = verify_news_publication("user:carol", variant_id=original, as_of=T0)
    missing = verify_news_publication("user:carol", variant_id=str(uuid4()), as_of=T0)
    assert unauth["status"] == missing["status"] == "UNAUTHORIZED"
    assert _normalise({k: v for k, v in unauth.items() if k != "object"}) == _normalise({k: v for k, v in missing.items() if k != "object"})
    assert "original text" not in _blob(unauth) and "LEAK" not in _blob(unauth) and card_id not in _blob(unauth)
    assert verify_news_publication("user:carol", card_id=card_id, as_of=T0)["status"] == "UNAUTHORIZED"
    assert verify_news_publication("public", variant_id=original, as_of=T0)["status"] == "UNAUTHORIZED"
    assert verify_news_publication("user:alice", card_id=card_id, as_of=T0)["status"] == "CHECKED_NOT_FOUND"

    # Broadcast at T1. Private recipient at old as_of T0 still cannot see future publicity.
    env.set_now(T1)
    svc.broadcast_variant(
        variant_id=original, channel="GLOBAL_MANDATORY", visibility_level="NORMAL",
        actor_id="user:rep", now=T1,
    )
    old_public = verify_news_publication("public", variant_id=original, as_of=T0)
    assert old_public["status"] == "UNAUTHORIZED"
    assert verify_news_publication("user:alice", variant_id=original, as_of=T0)["status"] == "CHECKED_NOT_FOUND"

    public_view = verify_news_publication("public", variant_id=original, as_of=T1)
    assert public_view["status"] == "CONFIRMED" and public_view["outcome"]["occurred"] is True
    assert public_view["detail"]["public"] is True and public_view["detail"]["in_period_broadcast"] is True
    assert public_view["detail"]["publicly_visible_now"] is True
    assert public_view["provenance"][0]["source_type"] == "news_original"
    assert public_view["provenance"][0]["source_id"] == card_id
    assert public_view["provenance"][0]["visibility"] == "public"
    assert public_view["provenance"][0]["disclosed_at"] == T1
    assert public_view["source_count"] == 1
    versions = public_view["provenance"][0]["details"]["versions"]
    assert len(versions) == 1 and versions[0]["relation"] == "original"
    assert versions[0]["public_broadcasts"][0]["channel"] == "GLOBAL_MANDATORY"
    assert versions[0]["public_broadcasts"][0]["broadcasted_at"] == T1
    # Private deliveries of another recipient are not exposed to the public observer.
    assert public_view["detail"]["deliveries_to_observer"] == []
    assert "user:alice" not in _blob(public_view["detail"]) and "user:alice" not in _blob(public_view["provenance"])

    # A retelling with identical text, a correction with parent link, and a second channel.
    retell, _ = svc.emit_variant(card_id=card_id, author_id="user:dave", text="original text", parent_variant_id=None, now=T1)
    correction, _ = svc.mutate_variant(parent_variant_id=original, editor_id="user:rep", new_text="corrected text", now=T1)
    svc.broadcast_variant(variant_id=retell, channel="SOCIAL", visibility_level="NORMAL", actor_id="user:dave", now=T1)
    svc.broadcast_variant(variant_id=correction, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="user:rep", now=T1)
    svc.broadcast_variant(variant_id=original, channel="SECOND_CHANNEL", visibility_level="NORMAL", actor_id="user:rep", now=T1)

    card_view = verify_news_publication("user:carol", card_id=card_id, as_of=T1)
    assert card_view["status"] == "CONFIRMED"
    # Same original card through several variants/channels/identical text counts as ONE source, not by text.
    assert len(card_view["provenance"]) == 1
    assert card_view["source_count"] == 1
    versions = card_view["provenance"][0]["details"]["versions"]
    assert {v["variant_id"] for v in versions} == {original, retell, correction}
    rel = {v["variant_id"]: v["relation"] for v in versions}
    assert rel[original] == "original"
    assert rel[retell] == "alternate"
    assert rel[correction] == "correction"
    assert "GLOBAL_MANDATORY" in card_view["provenance"][0]["details"]["channels"]
    assert "SOCIAL" in card_view["provenance"][0]["details"]["channels"]
    assert "SECOND_CHANNEL" in card_view["provenance"][0]["details"]["channels"]
    # Two broadcasts of the original on two channels are retained on the same source.
    original_versions = [v for v in versions if v["variant_id"] == original]
    assert len(original_versions[0]["public_broadcasts"]) == 2
    # Specific retelling / correction are both public facts.
    assert verify_news_publication("public", variant_id=retell, as_of=T1)["status"] == "CONFIRMED"
    corr = verify_news_publication("public", variant_id=correction, as_of=T1)
    assert corr["status"] == "CONFIRMED" and corr["detail"]["public"] is True

    # Half-open period: broadcast at T1 is excluded from [T0,T1), but the target is public,
    # so a limited CHECKED_NOT_FOUND (not an absolute negative) is returned with outside-period provenance.
    outside = verify_news_publication("user:carol", variant_id=original, period={"from": T0, "to": T1}, as_of=T1)
    assert outside["status"] == "CHECKED_NOT_FOUND"
    assert outside["detail"]["in_period_broadcast"] is False
    assert outside["detail"]["broadcast_outside_period"] is True
    in_period = verify_news_publication("user:carol", variant_id=original, period={"from": T1, "to": T2}, as_of=T1)
    assert in_period["status"] == "CONFIRMED"
    # A private, not-yet-public message with an unelapsed period is NOT_YET_DUE for its recipient.
    private_card, _ = svc.create_card(
        kind="LEAK", image_anchor_id=None, image_uri=None, truth_payload={}, symbols=[], tags=[],
        actor_id="user:rep", now=T1,
    )
    private_var, _ = svc.emit_variant(card_id=private_card, author_id="user:rep", text="soon", parent_variant_id=None, now=T1)
    svc.deliver_variant(
        variant_id=private_var, to_player_id="user:alice", from_actor_id="user:rep",
        visibility_level="PRIVATE", delivery_reason="PRIVATE_BRIEF", now=T1,
    )
    not_due = verify_news_publication("user:alice", variant_id=private_var, period={"from": T1, "to": T3}, as_of=T2)
    assert not_due["status"] == "NOT_YET_DUE"
    assert not_due["detail"]["public"] is False

    # Suppression hides the card from the current public feed but does not erase the broadcast fact.
    news_db.suppress_news(card_id, "test suppression")
    suppressed = verify_news_publication("user:carol", variant_id=original, as_of=T2)
    assert suppressed["status"] == "CONFIRMED"
    assert suppressed["detail"]["suppressed"] is True and suppressed["detail"]["publicly_visible_now"] is False


# ---------------------------------------------------------------------------
# 5. Company registration vs approved disclosure vs news publication
# ---------------------------------------------------------------------------


def test_company_registration_disclosure_and_news_are_separate(env):
    room = env.new_room()
    env.set_now(T0)
    _setup_company("AAA")
    env.set_now(T1)
    company_facts.record_company_fact(
        event_id="fact:aaa:1", source_type=company_facts.SOURCE_CONFIRMED_WORLD_EVENT,
        company_id="issuer:AAA", symbol="AAA", state="DISTRESSED", occurred_at=_dt(T1),
        reason="cash stress", evidence={"ref": "internal-1"}, now=_dt(T1),
    )

    # Internal system observer sees the formal registration change and the distinction from disclosures/news.
    internal = verify_company_registration(
        "system:auditor", symbol="AAA", basis="auto", period={"from": T1, "to": T2}, as_of=T2
    )
    _json_safe(internal)
    assert internal["status"] == "CONFIRMED" and internal["outcome"]["occurred"] is True
    assert internal["detail"]["basis"] == "internal_registration"
    assert internal["detail"]["registration_changed"] is True
    change = internal["detail"]["registration_changes"][0]
    assert change["from_state"] == "OPERATING" and change["to_state"] == "DISTRESSED"
    assert change["occurred_at"] == T1 and change["event_id"] == "fact:aaa:1"
    assert internal["detail"]["public_disclosures"] == [] and internal["detail"]["disclosed_changes"] == []
    assert internal["provenance"][0]["source_type"] == "company_registration"
    assert internal["coverage"]["complete"] is True and internal["coverage"]["scope"] == "company_registry"
    # Issuer self is also allowed the internal basis.
    self_view = verify_company_registration("issuer:AAA", symbol="AAA", basis="auto", as_of=T2)
    assert self_view["status"] == "CONFIRMED"
    # Half-open: the T1 change is outside [T0,T1).
    before = verify_company_registration(
        "system:auditor", symbol="AAA", basis="internal", period={"from": T0, "to": T1}, as_of=T2
    )
    assert before["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE" and before["outcome"]["occurred"] is False
    assert before["detail"]["registration_changed"] is False
    # Unelapsed period with no change in the partial window: NOT_YET_DUE.
    not_due = verify_company_registration(
        "system:auditor", symbol="AAA", basis="internal", period={"from": T2, "to": T3}, as_of=T2
    )
    assert not_due["status"] == "NOT_YET_DUE"
    # Non-internal observer explicitly asking internal basis: generic denial identical to unknown symbol.
    denied = verify_company_registration("user:alice", symbol="AAA", basis="internal", as_of=T2)
    missing_denied = verify_company_registration("user:alice", symbol="ZZZ", basis="internal", as_of=T2)
    assert denied["status"] == missing_denied["status"] == "UNAUTHORIZED"
    assert _normalise({k: v for k, v in denied.items() if k != "object"}) == _normalise({k: v for k, v in missing_denied.items() if k != "object"})
    assert "DISTRESSED" not in _blob(denied) and "cash stress" not in _blob(denied)

    # Public basis before any approval: limited public record, internal state withheld.
    public_before = verify_company_registration("user:alice", symbol="AAA", basis="auto", as_of=T2)
    assert public_before["status"] == "CHECKED_NOT_FOUND"
    assert public_before["outcome"]["occurred"] is None
    assert public_before["detail"]["internal_registration_observable"] is False
    assert public_before["detail"]["disclosures"] == []
    assert "DISTRESSED" not in _blob(public_before) and "cash stress" not in _blob(public_before)
    unknown_public = verify_company_registration("user:alice", symbol="ZZZ", basis="public", as_of=T2)
    assert unknown_public["status"] == "CHECKED_NOT_FOUND"
    assert _normalise({k: v for k, v in public_before.items() if k not in {"object", "detail"}}) == _normalise(
        {k: v for k, v in unknown_public.items() if k not in {"object", "detail"}}
    )

    # Approve disclosure at T1: public sees a disclosed STATE but no prior public state -> no confirmed change yet.
    company_facts.approve_company_disclosure(
        event_id="fact:aaa:1", approved_by="system:auditor", disclosed_at=_dt(T1), now=_dt(T1)
    )
    disclosed = verify_company_registration("user:alice", symbol="AAA", basis="auto", as_of=T2)
    assert disclosed["status"] == "CHECKED_NOT_FOUND"
    assert disclosed["detail"]["basis"] == "public_disclosure"
    assert len(disclosed["detail"]["disclosures"]) == 1
    d0 = disclosed["detail"]["disclosures"][0]
    assert d0["state"] == "DISTRESSED" and d0["occurred_at"] == T1 and d0["disclosed_at"] == T1
    assert d0["published_in_news"] is False and d0["news_broadcasted_at"] is None
    assert disclosed["detail"]["disclosed_changes"] == []
    assert disclosed["provenance"][0]["source_type"] == "company_disclosure"
    assert disclosed["provenance"][0]["occurred_at"] == T1 and disclosed["provenance"][0]["disclosed_at"] == T1
    assert "internal_registration_not_publicly_observable" in disclosed["coverage"]["gaps"]
    # Old as_of before disclosure sees nothing.
    old = verify_company_registration("user:alice", symbol="AAA", basis="public", as_of=T0)
    assert old["status"] == "CHECKED_NOT_FOUND" and old["detail"]["disclosures"] == [] and "DISTRESSED" not in _blob(old)

    # Publish the approved disclosure to news; the public projection includes only public fields.
    env.set_now(T2)
    outcomes = company_news.publish_ready_company_disclosures(
        now=_dt(T2), news_service=NewsService(SqliteEventStore()), event_store=SqliteEventStore(), reactor=None
    )
    assert len(outcomes) == 1 and outcomes[0].status == "PUBLISHED"
    published = verify_company_registration("user:alice", symbol="AAA", basis="auto", as_of=T2)
    d0 = published["detail"]["disclosures"][0]
    assert d0["published_in_news"] is True and d0["news_broadcasted_at"] == T2
    assert d0["news_variant_id"] and d0["news_card_id"]
    assert "internal-1" not in _blob(published)
    # Public news verification agrees with the disclosure's publication marker.
    news_pub = verify_news_publication("public", card_id=d0["news_card_id"], as_of=T2)
    assert news_pub["status"] == "CONFIRMED"
    assert news_pub["provenance"][0]["source_type"] == "news_original"
    # Internal view still separates registration truth, public disclosures and news publication.
    internal2 = verify_company_registration(
        "system:auditor", symbol="AAA", basis="internal", period={"from": T1, "to": T2}, as_of=T2
    )
    assert internal2["detail"]["registration_changed"] is True
    assert internal2["detail"]["public_disclosures"][0]["published_in_news"] is True
    assert internal2["detail"]["public_news_published_count"] == 1
    assert "news" in _blob(internal2["detail"]) and "registration_changes" in internal2["detail"]

    # Second formal change at T2, approved later at T2: now public disclosure shows a disclosed state change.
    env.set_now(T2)
    company_facts.record_company_fact(
        event_id="fact:aaa:2", source_type=company_facts.SOURCE_CONFIRMED_WORLD_EVENT,
        company_id="issuer:AAA", symbol="AAA", state="DEFAULTED", occurred_at=_dt(T2),
        reason="payment missed", evidence={"ref": "internal-2"}, now=_dt(T2),
    )
    company_facts.approve_company_disclosure(
        event_id="fact:aaa:2", approved_by="system:auditor", disclosed_at=_dt(T2), now=_dt(T2)
    )
    disclosed_change = verify_company_registration(
        "user:alice", symbol="AAA", basis="public", period={"from": T2, "to": T3}, as_of=T3
    )
    assert disclosed_change["status"] == "CONFIRMED" and disclosed_change["outcome"]["occurred"] is True
    assert disclosed_change["detail"]["basis"] == "public_disclosure"
    changes = disclosed_change["detail"]["disclosed_changes"]
    assert len(changes) == 1 and changes[0]["from_state"] == "DISTRESSED" and changes[0]["to_state"] == "DEFAULTED"
    assert changes[0]["occurred_at"] == T2
    assert len(disclosed_change["detail"]["disclosures"]) == 2
    # Public query for the earlier period remains non-confirmed (no public baseline then, and public records limited).
    old_period = verify_company_registration(
        "user:alice", symbol="AAA", basis="public", period={"from": T0, "to": T2}, as_of=T3
    )
    assert old_period["status"] == "CHECKED_NOT_FOUND"
    # Internal view at T3: two registration changes; unapproved facts would still be visible internally.
    internal3 = verify_company_registration(
        "system:auditor", symbol="AAA", basis="internal", period={"from": T0, "to": T3}, as_of=T3
    )
    assert internal3["status"] == "CONFIRMED"
    states = [(c["from_state"], c["to_state"]) for c in internal3["detail"]["registration_changes"]]
    assert states == [("OPERATING", "DISTRESSED"), ("DISTRESSED", "DEFAULTED")]


# ---------------------------------------------------------------------------
# 6. Two worlds differing only in private facts; read-only/repeat/restart
# ---------------------------------------------------------------------------


def _private_world(env, *, with_payment: bool):
    room = env.new_room()
    env.set_now(T1)
    svc = _service()
    cid = _create_contract(
        svc, title="private payment contract",
        rules=[_rule("r_pay", [_transfer("user:alice", "user:bob", 300.0)])],
        parties=["user:alice", "user:bob"], required_signers=["user:alice", "user:bob"], creator="user:alice",
    )
    if with_payment:
        svc.run_rules(contract_id=cid, actor_id="user:alice")
    return room, cid


def test_two_worlds_private_facts_do_not_change_unauthorized_outputs(env):
    room_a, cid_a = _private_world(env, with_payment=True)
    room_b, cid_b = _private_world(env, with_payment=False)

    def outputs(room, cid):
        with env.use(room):
            env.set_now(T2)
            out = {
                "contract": verify_contract_execution("user:carol", contract_id=cid, as_of=T2),
                "account": verify_account_payment("user:carol", account_id="user:alice", as_of=T2),
                "transfer": verify_asset_transfer("user:carol", asset_type="CASH", symbol="CASH", from_account="user:alice", as_of=T2),
                "investigate": investigate("user:carol", "user:alice", as_of=T2),
                "unknown_contract": verify_contract_execution("user:carol", contract_id=str(uuid4()), as_of=T2),
                "unknown_account": verify_account_payment("user:carol", account_id="user:ghost", as_of=T2),
            }
            return out

    a = outputs(room_a, cid_a)
    b = outputs(room_b, cid_b)
    for key in ("contract", "account", "transfer", "investigate"):
        assert a[key]["status"] == b[key]["status"] == "UNAUTHORIZED"
        assert _normalise({k: v for k, v in a[key].items() if k not in {"object", "subject"}}) == _normalise(
            {k: v for k, v in b[key].items() if k not in {"object", "subject"}}
        )
        blob = _blob({k: v for k, v in a[key].items() if k not in {"object", "subject"}})
        for secret in ("300", "user:alice", "user:bob", cid_a):
            assert secret not in blob
    # The existence of a funded/paid private account cannot be probed by an outsider:
    # an existing private target and an invented target look the same (except caller-supplied echo).
    for existing, missing in (("account", "unknown_account"), ("contract", "unknown_contract")):
        assert a[existing]["status"] == a[missing]["status"] == "UNAUTHORIZED"
        assert _normalise({k: v for k, v in a[existing].items() if k != "object"}) == _normalise(
            {k: v for k, v in a[missing].items() if k != "object"}
        )
    # Authorized parties see different facts in the two worlds.
    with env.use(room_a):
        alice_a = verify_account_payment("user:alice", account_id="user:alice", as_of=T2)
        bob_a = verify_account_payment("user:bob", account_id="user:bob", as_of=T2)
    with env.use(room_b):
        alice_b = verify_account_payment("user:alice", account_id="user:alice", as_of=T2)
        bob_b = verify_account_payment("user:bob", account_id="user:bob", as_of=T2)
    assert alice_a["status"] == "CONFIRMED" and alice_b["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    assert bob_a["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE" and bob_b["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
    with env.use(room_a):
        batch_execution_a = verify_contract_execution("user:alice", contract_id=cid_a, as_of=T2)
        assert batch_execution_a["status"] == "CONFIRMED"
    with env.use(room_b):
        assert verify_contract_execution("user:alice", contract_id=cid_b, as_of=T2)["status"] == "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"


def test_verification_is_read_only_stable_across_repeats_and_reconnect(env):
    room = env.new_room()
    env.set_now(T0)
    _setup_company("AAA")
    _issue_right(holder="user:alice", credential_id="right:slot-ro", expires_at=T4, now=T0)
    news_svc = NewsService(SqliteEventStore())
    card_id, _ = news_svc.create_card(
        kind="LEAK", image_anchor_id=None, image_uri=None, truth_payload={}, symbols=["AAA"], tags=[],
        actor_id="user:rep", now=T0,
    )
    variant, _ = news_svc.emit_variant(card_id=card_id, author_id="user:rep", text="public note", parent_variant_id=None, now=T0)
    env.set_now(T1)
    news_svc.broadcast_variant(variant_id=variant, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="user:rep", now=T1)
    svc = _service()
    cid = _create_contract(
        svc, title="read only contract",
        rules=[_rule("r_pay", [_transfer("user:alice", "user:bob", 500.0)])],
        parties=["user:alice", "user:bob"], required_signers=["user:alice", "user:bob"], creator="user:alice",
    )
    svc.run_rules(contract_id=cid, actor_id="user:alice")
    company_facts.record_company_fact(
        event_id="fact:ro:1", source_type=company_facts.SOURCE_CONFIRMED_WORLD_EVENT,
        company_id="issuer:AAA", symbol="AAA", state="DISTRESSED", occurred_at=_dt(T1),
        reason="stress", evidence={}, now=_dt(T1),
    )
    company_facts.approve_company_disclosure(event_id="fact:ro:1", approved_by="system:auditor", disclosed_at=_dt(T1), now=_dt(T1))
    env.set_now(T2)

    before = _fingerprint()
    calls = [
        lambda: verify_contract_execution("user:alice", contract_id=cid, as_of=T2),
        lambda: verify_account_payment("user:alice", account_id="user:alice", as_of=T2),
        lambda: verify_asset_transfer("user:bob", asset_type="RIGHT", symbol="right:slot-ro", as_of=T2),
        lambda: verify_right_validity("user:alice", credential_id="right:slot-ro", as_of=T2),
        lambda: verify_right_usage("user:alice", credential_id="right:slot-ro", as_of=T2),
        lambda: verify_news_publication("public", variant_id=variant, as_of=T2),
        lambda: verify_company_registration("system:auditor", symbol="AAA", as_of=T2),
        lambda: verify_company_registration("user:alice", symbol="AAA", as_of=T2),
        lambda: investigate("user:alice", "user:alice", as_of=T2),
        lambda: investigate("public", "issuer:AAA", as_of=T2),
    ]
    first = []
    for call in calls:
        result = call()
        _json_safe(result)
        first.append(result)
    assert _fingerprint() == before, "fact verification and investigation must not write any table"
    # Exact repeat determinism.
    second = [call() for call in calls]
    assert second == first
    # Reconnect and re-read: deterministic same results; expired credential check still writes nothing.
    close_connection(room)
    room_id_var.set(room)
    third = [call() for call in calls]
    assert third == first
    # Lazy expiry of an expired-right query must not append EXPIRED events.
    before_expiry = _fingerprint()
    rights_service.issue_credential(
        credential_id="right:expire-me", kind="SHIPPING_SLOT", issuer_id="user:issuer",
        holder_id="user:alice", subject_id="voyage:x", event_id="issue:expire-me",
        expires_at=_dt(T1), now=T0,
    )
    before_expiry = _fingerprint()
    expired = verify_right_validity("user:alice", credential_id="right:expire-me", as_of=T2)
    assert expired["status"] == "CONFIRMED_NOT_VALID" and expired["detail"]["reason"] == "EXPIRED"
    assert _fingerprint() == before_expiry
    assert get_connection().execute("SELECT COUNT(*) FROM right_events WHERE credential_id = 'right:expire-me'").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# 7. Investigation: bounded, authorized leads from existing traces
# ---------------------------------------------------------------------------


def test_investigate_bounded_authorized_leads_and_public_company_trace(env):
    room = env.new_room()
    env.set_now(T0)
    _setup_company("AAA")
    _issue_right(holder="user:alice", credential_id="right:slot-inv", expires_at=T4, now=T0)
    _seed_equity(["user:alice", "user:bob"], "AAA", 4.0)
    env.set_now(T1)
    svc = _service()
    cid = _create_contract(
        svc, title="alice payment",
        rules=[_rule("r_pay", [_transfer("user:alice", "user:bob", 500.0)])],
        parties=["user:alice", "user:bob"], required_signers=["user:alice", "user:bob"], creator="user:alice",
    )
    svc.run_rules(contract_id=cid, actor_id="user:alice")
    # Company: one approved + published state; a second internal-only state.
    company_facts.record_company_fact(
        event_id="fact:inv:1", source_type=company_facts.SOURCE_CONFIRMED_WORLD_EVENT,
        company_id="issuer:AAA", symbol="AAA", state="DISTRESSED", occurred_at=_dt(T1),
        reason="stress", evidence={}, now=_dt(T1),
    )
    company_facts.approve_company_disclosure(event_id="fact:inv:1", approved_by="system:auditor", disclosed_at=_dt(T1), now=_dt(T1))
    company_news.publish_ready_company_disclosures(now=_dt(T1), news_service=NewsService(SqliteEventStore()), event_store=SqliteEventStore(), reactor=None)
    env.set_now(T2)
    company_facts.record_company_fact(
        event_id="fact:inv:2", source_type=company_facts.SOURCE_CONFIRMED_WORLD_EVENT,
        company_id="issuer:AAA", symbol="AAA", state="DEFAULTED", occurred_at=_dt(T2),
        reason="secret default", evidence={}, now=_dt(T2),
    )
    env.set_now(T3)

    # Authorized account investigation.
    inv = investigate("user:alice", "user:alice", as_of=T3, limit=20)
    _json_safe(inv)
    assert inv["status"] == "OK"
    kinds = {lead["kind"] for lead in inv["leads"]}
    assert {"cash_payment", "position", "right", "contract"} <= kinds
    assert inv["limit"] == 20 and len(inv["leads"]) <= 20
    assert inv["sources"] and inv["next_queries"]
    assert inv["explanation"]["inference"] == "none" and inv["explanation"]["model_calls"] == 0
    # No private data of others leaked through alice's investigation.
    # Authorized alice sees her own payment amount; unauthorized investigation leaks nothing.
    assert "user:bob" not in _blob(inv["leads"])
    # Limit is enforced and truncation is reported, never unbounded.
    small = investigate("user:alice", "user:alice", as_of=T3, limit=1)
    assert len(small["leads"]) == 1
    assert "leads_truncated" in small["gaps"]
    # Unauthorized and nonexistent account subjects are indistinguishable.
    denied = investigate("user:carol", "user:alice", as_of=T3)
    missing = investigate("user:carol", "user:ghost", as_of=T3)
    assert denied["status"] == missing["status"] == "UNAUTHORIZED"
    assert denied["leads"] == missing["leads"] == [] and denied["sources"] == []
    assert _normalise({k: v for k, v in denied.items() if k != "subject"}) == _normalise({k: v for k, v in missing.items() if k != "subject"})
    assert "500" not in _blob(denied) and "right:slot-inv" not in _blob(denied)

    # Readable contract investigation vs unauthorized contract.
    contract_inv = investigate("user:alice", f"contract:{cid}", as_of=T3)
    assert contract_inv["status"] == "OK"
    assert {lead["kind"] for lead in contract_inv["leads"]} >= {"contract_status", "contract_settlement"}
    assert investigate("user:carol", f"contract:{cid}", as_of=T3)["status"] == "UNAUTHORIZED"
    # Company investigation is public-only: approved disclosure + public news, NOT the undisclosed second state.
    company_inv = investigate("public", "issuer:AAA", as_of=T3)
    assert company_inv["status"] == "OK"
    ckinds = {lead["kind"] for lead in company_inv["leads"]}
    assert "company_disclosure" in ckinds and "public_news" in ckinds
    blob = _blob({"leads": company_inv["leads"], "sources": company_inv["sources"]})
    assert "DISTRESSED" in blob
    assert "DEFAULTED" not in blob and "secret default" not in blob
    assert "statement_adapter_unavailable" in company_inv["gaps"]
    # Same for a nonexistent symbol: no private registration existence oracle.
    ghost_company = investigate("public", "issuer:ZZZ", as_of=T3)
    assert ghost_company["status"] == "OK"
    assert all(lead["kind"] in {"named_statement"} for lead in ghost_company["leads"])
    assert "DEFAULTED" not in _blob(ghost_company)


# ---------------------------------------------------------------------------
# 8. Public API shape / JSON safety / validation
# ---------------------------------------------------------------------------


def test_result_shape_json_safety_and_validation(env):
    room = env.new_room()
    env.set_now(T2)
    result = verify_news_publication("public", card_id=str(uuid4()), as_of=T2)
    assert set(result) >= {
        "schema_version", "query_id", "fact_type", "object", "period", "as_of", "status",
        "outcome", "detail", "provenance", "source_count", "coverage", "unknowns", "explanation", "next_queries",
    }
    assert result["status"] == "UNAUTHORIZED" and result["outcome"]["determination"] == "denied"
    _json_safe(result)
    assert result["fact_type"] == "news_publication"
    assert result["as_of"] == T2
    assert result["period"]["as_of_inclusive"] is True
    assert result["coverage"]["redacted"] is True
    with pytest.raises(FactQueryError):
        verify_news_publication("public", as_of=T2)
    with pytest.raises(FactQueryError):
        verify_account_payment("user:alice", account_id="user:alice", period={"from": T2, "to": T1}, as_of=T2)
    with pytest.raises(FactQueryError):
        verify_fact("asset_transfer", "user:alice", {"asset_type": "BOND", "symbol": "X"}, as_of=T2)
    # Unknown target field is rejected; unsupported fact type returns a structured result.
    with pytest.raises(FactQueryError):
        verify_fact("contract_execution", "user:alice", {"contract_id": "x", "surprise": 1}, as_of=T2)
    unknown = verify_fact("not_a_fact", "user:alice", {"a": 1}, as_of=T2)
    assert unknown["status"] == "UNSUPPORTED_FACT_TYPE"
    _json_safe(unknown)
    # Malformed as_of raises rather than silently using now.
    with pytest.raises(FactQueryError):
        verify_news_publication("public", card_id="x", as_of="not-a-date")
    # A public observer cannot read private account facts even with an empty/None observer.
    for observer in (None, "public", "anonymous"):
        denied = verify_account_payment(observer, account_id="user:alice", as_of=T2)
        assert denied["status"] == "UNAUTHORIZED"
