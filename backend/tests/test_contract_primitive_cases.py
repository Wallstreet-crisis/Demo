"""Contract primitive expressiveness acceptance (设计/13 P1, 设计/14 §1/§4).

Scope of this file
------------------
Only tests and the gap report below.  No production file, shared fixture or
other test is modified.  Every case runs the real ``ContractService``,
``contract_rules`` evaluator, SQLite ledger and ``services/rights`` registry
against a throw-away room database under ``tmp_path``.  Initial balances and
positions are seeded as fixture state; every contract execution is real and
asserted through committed ledger rows, right rows/events and event-store rows.
No online model, HTTP route or shared player database is touched.

Units / precision
-----------------
Ledger amounts are integer-like credits, but the design-13 §3 table is stated
in 万 (10,000 credits).  ``WAN = 10_000.0`` converts 万 to ledger credits at
two-decimal precision (matching ``bluegold.CURRENCY``), e.g. 20 万 = 200_000
credits, 4 万 = 40_000 credits.  ``quantity.expr`` formulas below are the
design-13 §3 formulas evaluated in credits:

    主付款 = min(20万, cash:pool)
    担保付款 = min(4万, max(0, 20万 - cash:pool))

Coverage map (设计/13 §5 P1)
----------------------------
1. Conditional financing: cash: / pos: / price: / contract.status: /
   contract.runs: variables, condition true vs false, same-rule vs later-rule
   evaluation timing, and same-round ``contract.runs`` visibility (the current
   engine persists rule_state after each executed rule inside the transaction).
2. Independent loan: disbursement, purchase and repayment are separate
   contracts; successful disbursement vs repayment obligation; status-only
   gates fail when nothing was actually disbursed (``runs``/SETTLED != paid).
3. Direct payment to seller (multi-payer group); atomic CASH+EQUITY and
   CASH+RIGHT delivery; no half payment when funds/right are unavailable.
4. Guarantee formula table 12/16/19/20/28, SETTLED vs full target, no automatic
   original debt, guarantor-with-1 behavior under proportional / AON / priority
   split rules; quantity.expr uses min/max/sub (guarantee) and add (indemnity).
5. Fixed conditional indemnity, fixed-pool revenue allocation and account
   isolation, manual once exercise + authorization, RIGHT transfer/lock/
   expiry (contract and registry paths), and distinct consequences of failed
   execution.
6. Promise vs commercial goal counterexamples: payment condition that is not
   "obtained backup capacity", executed-once-but-paid-zero, SETTLED-but-short;
   confirmed facts vs formula obligation vs independent debt are kept apart.
7. Gaps that cannot be expressed without extending the language (see below).

Gap report (report + strict xfail tests)
----------------------------------------
G1  No readable actual-paid amount / fulfillment of another obligation.
    Existing variables are cash, pos, price, contract.status and contract.runs
    only.  Two post-hoc guarantee worlds with identical current cash, positions,
    prices, debt status DEFAULTED and runs=1 but actual paid 16 万 vs 19 万
    require top-ups of 4 万 vs 1 万; any expression over the existing variables
    produces the same number.  The paid amounts ARE reconstructable off-line
    from ledger rows by settlement_event_id and from DEFAULTED payload
    fill_ratio/shortfall_by_from (asserted in the companion test); what is
    missing is a rule-readable reference to that paid amount, so an automatic
    post-hoc top-up cannot be expressed.  Tests:
      - test_gap_indistinguishable_worlds_have_identical_visible_state_but_different_paid
      - test_gap_posthoc_shortfall_topup_cannot_be_derived_from_existing_vars (xfail)
    Best existing alternatives and losses:
      * read-only reconciliation from ledger/defaulted evidence (already
        possible): can tell a human/auditor 4 万 or 1 万 remains, but does not
        execute a payment rule and cannot enforce an automatic top-up;
      * one-rule formula at origination from a dedicated pool (设计13 §3 table):
        works only when debt and guarantee are written together and the pool is
        the only source; it cannot be attached after the debt settled and breaks
        when unrelated flows touch the pool/escrow or when debt payments come
        from several accounts;
      * a dedicated escrow account as sole payee and reading cash:escrow: breaks
        as soon as the escrow has any unrelated flow (as in the aligned world);
      * splitting the debt into many once tranches and summing ``contract.runs``:
        requires pre-splitting at origination, only reveals fully paid tranches,
        and cannot measure partial fills inside a tranche;
      * gating on contract.status / runs: shows DEFAULTED vs SETTLED, never how
        much was paid (see 2b below).
G2  No deadline / expiry window for manual once (or a time variable in
    conditions).  should_run only supports once and interval (not-before,
    max_runs, hard cap); resolve_var has no time namespace.  A pure-cash
    commitment exercised after its agreed deadline still executes.  Test:
      - test_gap_manual_once_has_no_deadline_or_time_gate (xfail)
    Best existing alternatives and losses:
      * pair the payment with an expiring RIGHT in the same atomic rule (tested
        in test_atomic_cash_right_exchange_...), or rely on an external
        termination call/authority event; this only works when an expiring
        right is part of the deal, and pure cash options/commitments cannot be
        blocked at all inside the contract language.
G3  Fixed in the current working tree: a LOCKED RIGHT is now unavailable to
    contract-mediated transfers as well as direct rights service transfer /
    consume, so a lock is an effective restriction for design14 example 1.
    Tests:
      - test_locked_right_is_blocked_by_both_rights_service_and_contract
      - test_locked_right_cannot_be_transferred_by_contract
G4  No RIGHT/fulfillment variable in conditions.  A payment condition can only
    read cash/pos/price/contract.status/contract.runs, so "pay only if the buyer
    actually holds a valid backup slot" cannot be written as a condition.
    Available approximations: (a) put CASH and RIGHT in the same atomic rule
    (then cash only moves iff the right moves), or (b) gate on the SETTLED
    status of a dedicated delivery contract whose only leg is the RIGHT
    transfer.  Loss: (a) couples payment to transfer and cannot pay a later fee
    only while validity persists; (b) status only proves the registry transfer
    recorded by that contract, not physical capacity/fulfillment, and a zero-
    quantity delivery rule can even be SETTLED with zero right movement.
    Counterexample: test_payment_condition_can_be_met_without_backup_capacity.

Other evidence findings recorded by tests (not necessarily language gaps)
-------------------------------------------------------------------------
* run_rules marks a contract SETTLED silently: no ``contract.settled`` event is
  appended (unlike settle_contract).  A rule execution event can carry a
  non-null ``settlement_event_id`` while zero ledger rows share that id.
  ``runs``, ``executed=True``, SETTLED and even ``settlement_event_id`` are not
  proof of payment; the ledger rows for that event id are.
* Without ``default_policy.params.min_fill_ratio = 1.0`` a multi-leg CASH rule
  can partially fill proportionally; with it, all legs must be fully available.
  Any rule containing a RIGHT is all-or-nothing even without the policy.
* The §3 guarantee formula in one rule scales ALL legs down proportionally when
  the guarantor is short, suppressing the main payment that the pool could
  cover; under all-or-nothing the whole group pays nothing.  A guarantee-first
  two-rule split capped by ``cash:guarantor`` gives payment priority, but
  redefines the guarantee obligation, loses the guarantor-default signal and is
  not atomic across the two rules.
* A later rule in the same run_rules call sees money moved by an earlier rule,
  and (in the current working tree, where contracts.py persists rule_state
  after each executed rule inside the same transaction) also sees that rule's
  incremented ``contract.runs``.  A rule still cannot spend money arriving
  within the same rule.

Working-tree note
-----------------
These cases import no bluegold module and depend only on contract_rules,
contracts, ledger and rights.  The same-round ``contract.runs`` assertion
reflects current contracts.py (rule_state persisted per executed rule); if
that changes back, update that case.  If G1/G2 are closed by extending the
    language, add the new variable/field to the gap cases.  G3 is covered by
    ordinary passing regressions (a LOCKED right stays with its holder).
"""

from __future__ import annotations

import json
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
from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.contracts import init_contracts_schema
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore, init_event_store_schema
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.infra.sqlite.market import init_market_schema, record_trade
from ifrontier.infra.sqlite.rights import get_right_row, init_rights_schema, list_right_events
from ifrontier.services.account_authority import account_controller_actors
from ifrontier.services.contract_rules import resolve_var, should_run
from ifrontier.services.contracts import ContractService, trusted_system_execution
from ifrontier.services.rights import (
    RightUnavailableError,
    RightVersionError,
    cancel_credential,
    consume_credential,
    get_credential,
    issue_credential,
    lock_credential,
    transfer_credential,
    unlock_credential,
    verify_credential,
)


FIXED_NOW = datetime(2026, 12, 17, 15, 0, 0, tzinfo=timezone.utc)
FIXED_NOW_ISO = FIXED_NOW.isoformat()
WAN = 10_000.0
ALL_OR_NOTHING = {"params": {"min_fill_ratio": 1.0}}


# ---------------------------------------------------------------------------
# isolation fixture: minimal real schema in tmp_path, no shared room/default db
# ---------------------------------------------------------------------------


@pytest.fixture
def room(tmp_path, monkeypatch):
    rid = f"primitive-{uuid4().hex[:12]}"
    token = room_id_var.set(rid)
    base = tmp_path / "rooms"
    base.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sqlite_db, "_get_db_path", lambda room_id: base / f"{room_id}.db")
    monkeypatch.setattr(room_meta, "get_room_meta_path", lambda room_id: base / f"{room_id}-meta.json")
    monkeypatch.setattr(room_meta, "get_rooms_dir", lambda: base)
    monkeypatch.setattr(room_meta, "get_legacy_db_path", lambda: base / "legacy.db")
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "false")
    monkeypatch.setenv("IF_GAME_NOW_UTC", FIXED_NOW_ISO)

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
    init_rights_schema()
    init_market_schema()
    # Prices so held positions are valued without "missing price" noise.
    record_trade(
        symbol="COLLATERAL",
        price=10_000.0,
        quantity=1.0,
        occurred_at=FIXED_NOW,
        event_id=f"fixture-price-collateral-{uuid4().hex}",
    )
    record_trade(
        symbol="BG-ASSET",
        price=10_000.0,
        quantity=1.0,
        occurred_at=FIXED_NOW,
        event_id=f"fixture-price-asset-{uuid4().hex}",
    )
    try:
        yield rid
    finally:
        close_connection(rid)
        room_id_var.reset(token)


# ---------------------------------------------------------------------------
# small helpers (all operate on the real engine / real database)
# ---------------------------------------------------------------------------


def _wan(value: float) -> float:
    return float(value) * WAN


def _service() -> ContractService:
    return ContractService(SqliteEventStore())


def _seed_account(account_id: str, cash: float = 0.0, positions: dict[str, float] | None = None) -> None:
    create_account(account_id, owner_type="user", initial_cash=float(cash))
    if positions:
        conn = get_connection()
        with conn:
            for symbol, quantity in positions.items():
                conn.execute(
                    "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?) "
                    "ON CONFLICT(account_id, symbol) DO UPDATE SET quantity = excluded.quantity",
                    (account_id, str(symbol), float(quantity)),
                )


def _cash(account_id: str) -> float:
    return float(get_snapshot(account_id).cash)


def _positions(account_id: str) -> dict[str, float]:
    return {str(k): float(v) for k, v in get_snapshot(account_id).positions.items()}


def _transfer(
    frm: str,
    to: str,
    quantity,
    *,
    asset_type: str = "CASH",
    symbol: str = "CASH",
) -> dict:
    return {
        "from": frm,
        "to": to,
        "asset_type": asset_type,
        "symbol": symbol,
        "quantity": quantity,
    }


def _rule(
    rule_id: str,
    *,
    condition=True,
    transfers: list[dict] | None = None,
    schedule: dict | None = None,
) -> dict:
    return {
        "rule_id": rule_id,
        "schedule": schedule or {"type": "once"},
        "condition": condition,
        "actions": {"transfers": list(transfers or [])},
    }


def _op(op: str, *args) -> dict:
    """A value expression as used inside quantity.expr (or nested in another op)."""
    return {"op": op, "args": list(args)}


def _expr(op: str, *args) -> dict:
    """A transfer quantity that is computed by an expression."""
    return {"expr": _op(op, *args)}


def _var(name: str) -> dict:
    return {"var": name}


def _create_active(
    service: ContractService,
    *,
    title: str,
    parties: list[str],
    rules: list[dict] | None = None,
    transfers: list[dict] | None = None,
    default_policy: dict | None = None,
    trigger_policy: dict | None = None,
    creator: str | None = None,
) -> str:
    terms: dict = {}
    if rules is not None:
        terms["rules"] = rules
    if transfers is not None:
        terms["transfers"] = transfers
    if default_policy is not None:
        terms["default_policy"] = default_policy
    actor = creator or parties[0]
    # Project accounts are controlled by their user:<name> identity; add the
    # controller signers so every outgoing leg has a signed controller.
    signers = list(parties)
    for party in parties:
        for controller in sorted(account_controller_actors(party)):
            if controller not in signers:
                signers.append(controller)
    cid = service.create_contract(
        kind="RULES",
        title=title,
        terms=terms,
        parties=list(parties),
        required_signers=signers,
        actor_id=actor,
        trigger_policy=trigger_policy
        or {"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}},
    )
    for signer in signers:
        service.sign_contract(contract_id=cid, signer=signer)
    service.activate_contract(contract_id=cid, actor_id=actor)
    return cid


def _event_kind(raw: object) -> str:
    text = str(raw).lower().replace("eventtype.", "")
    if text.startswith("contract."):
        return "contract_" + text.split(".", 1)[1]
    return text


def _events(contract_id: str) -> list[dict]:
    rows = get_connection().execute(
        "SELECT event_id, event_type, payload_json, correlation_id, actor_user_id "
        "FROM events WHERE contract_id = ? ORDER BY rowid",
        (contract_id,),
    ).fetchall()
    out = []
    for row in rows:
        out.append(
            {
                "event_id": str(row["event_id"]),
                "raw_type": str(row["event_type"]),
                "kind": _event_kind(row["event_type"]),
                "payload": json.loads(row["payload_json"] or "{}"),
                "correlation_id": row["correlation_id"],
                "actor_user_id": row["actor_user_id"],
            }
        )
    return out


def _rule_events(contract_id: str) -> list[dict]:
    return [event for event in _events(contract_id) if event["kind"] == "contract_rule_executed"]


def _defaulted_events(contract_id: str) -> list[dict]:
    return [event for event in _events(contract_id) if event["kind"] == "contract_defaulted"]


def _settled_events(contract_id: str) -> list[dict]:
    return [event for event in _events(contract_id) if event["kind"] == "contract_settled"]


def _event_id_for_rule(contract_id: str, rule_id: str) -> str:
    matches = [
        event
        for event in _rule_events(contract_id)
        if event["payload"].get("rule_id") == rule_id and event["payload"].get("executed") is True
    ]
    assert len(matches) == 1, matches
    settlement_event_id = matches[0]["payload"].get("settlement_event_id")
    assert settlement_event_id, "executed rule must expose its settlement_event_id"
    return str(settlement_event_id)


def _ledger_for(event_id: str) -> list[tuple[str, str, str, float]]:
    rows = get_connection().execute(
        "SELECT account_id, asset_type, symbol, delta FROM ledger_entries "
        "WHERE event_id = ? ORDER BY rowid",
        (str(event_id),),
    ).fetchall()
    return [
        (str(r["account_id"]), str(r["asset_type"]), str(r["symbol"]), float(r["delta"]))
        for r in rows
    ]


def _all_ledger_rows() -> list[tuple[str, str, str, float]]:
    rows = get_connection().execute(
        "SELECT account_id, asset_type, symbol, delta FROM ledger_entries ORDER BY rowid"
    ).fetchall()
    return [
        (str(r["account_id"]), str(r["asset_type"]), str(r["symbol"]), float(r["delta"]))
        for r in rows
    ]


def _assert_ledger(event_id: str, expected: list[tuple[str, str, str, float]]) -> None:
    assert sorted(_ledger_for(event_id)) == sorted(expected)


def _record_trade_at(symbol: str, price: float, at: datetime) -> None:
    record_trade(
        symbol=symbol,
        price=price,
        quantity=1.0,
        occurred_at=at,
        event_id=f"test-price-{uuid4().hex}",
    )


def _set_now(monkeypatch, at: datetime | str) -> None:
    iso = at.isoformat() if isinstance(at, datetime) else str(at)
    monkeypatch.setenv("IF_GAME_NOW_UTC", iso)


def _issue_slot(
    credential_id: str,
    *,
    holder: str,
    issuer: str = "test:carrier",
    subject: str = "voyage:primitive:1",
    expires_at: datetime | None = None,
) -> None:
    issue_credential(
        credential_id=credential_id,
        kind="SHIPPING_SLOT",
        issuer_id=issuer,
        holder_id=holder,
        subject_id=subject,
        event_id=f"issue-{uuid4().hex}",
        expires_at=expires_at or (FIXED_NOW + timedelta(days=1)),
        now=FIXED_NOW,
    )


def _new_credential_id(prefix: str = "slot") -> str:
    return f"{prefix}-{uuid4().hex[:10]}"


# ===========================================================================
# 1. Conditional financing + evaluation timing
# ===========================================================================


@pytest.mark.parametrize(
    ("variable", "expect_pay"),
    [
        ("cash", True),
        ("cash", False),
        ("pos", True),
        ("pos", False),
        ("price", True),
        ("price", False),
        ("contract.status", True),
        ("contract.status", False),
        ("contract.runs", True),
        ("contract.runs", False),
    ],
    ids=[
        "cash-ok",
        "cash-fail",
        "pos-ok",
        "pos-fail",
        "price-ok",
        "price-fail",
        "contract-status-ok",
        "contract-status-fail",
        "contract-runs-ok",
        "contract-runs-fail",
    ],
)
def test_conditional_financing_reads_each_existing_variable(
    room, variable: str, expect_pay: bool
) -> None:
    svc = _service()
    bank = "bank:fin"
    buyer = "project:buyer"
    carrier = "external:carrier"
    _seed_account(bank, _wan(22))
    _seed_account(carrier, _wan(100))

    gate: str | None = None
    if variable == "cash":
        _seed_account(buyer, _wan(60) if expect_pay else _wan(40))
        condition = {"op": ">=", "left": _var(f"cash:{buyer}"), "right": _wan(50)}
    elif variable == "pos":
        _seed_account(buyer, _wan(60), {"COLLATERAL": 10.0 if expect_pay else 5.0})
        condition = {"op": ">=", "left": _var(f"pos:{buyer}:COLLATERAL"), "right": 10}
    elif variable == "price":
        _seed_account(buyer, _wan(60))
        if not expect_pay:
            _record_trade_at("COLLATERAL", 5_000.0, FIXED_NOW + timedelta(seconds=5))
        condition = {"op": ">=", "left": _var("price:COLLATERAL"), "right": 10_000}
    else:
        _seed_account(buyer, _wan(60))
        gate = _create_active(
            svc,
            title="credit gate",
            parties=[carrier, buyer],
            rules=[_rule("r_gate", transfers=[_transfer(carrier, buyer, _wan(1))])],
            creator=carrier,
        )
        if expect_pay:
            svc.run_rules(contract_id=gate, actor_id=carrier)
        if variable == "contract.status":
            condition = {"op": "==", "left": _var(f"contract.status:{gate}"), "right": "SETTLED"}
        else:
            condition = {"op": ">=", "left": _var(f"contract.runs:{gate}:r_gate"), "right": 1}

    buyer_before = _cash(buyer)
    bank_before = _cash(bank)
    cid = _create_active(
        svc,
        title=f"conditional financing ({variable})",
        parties=[bank, buyer],
        rules=[
            _rule(
                "r_finance",
                condition=condition,
                transfers=[_transfer(bank, buyer, _wan(18))],
            )
        ],
        creator=bank,
    )
    svc.run_rules(contract_id=cid, actor_id=bank)

    events = _events(cid)
    rules = _rule_events(cid)
    assert len(rules) == 1
    payload = rules[0]["payload"]
    assert payload["rule_id"] == "r_finance"
    assert payload["evaluated"] is True
    record = get_contract_record(cid)

    if expect_pay:
        assert payload["executed"] is True
        assert payload["reason"] is None
        event_id = _event_id_for_rule(cid, "r_finance")
        assert _cash(buyer) == pytest.approx(buyer_before + _wan(18))
        assert _cash(bank) == pytest.approx(bank_before - _wan(18))
        _assert_ledger(
            event_id,
            [
                (bank, "CASH", "CASH", -_wan(18)),
                (buyer, "CASH", "CASH", _wan(18)),
            ],
        )
        assert record.status == "SETTLED"
        assert record.rule_state["r_finance"]["runs"] == 1
        assert _defaulted_events(cid) == []
        assert _settled_events(cid) == []  # run_rules settles silently
    else:
        assert payload["executed"] is False
        assert payload["reason"] == "condition false"
        assert payload["settlement_event_id"] is None
        assert _cash(buyer) == pytest.approx(buyer_before)
        assert _cash(bank) == pytest.approx(bank_before)
        assert _all_ledger_rows() == []
        assert record.status == "ACTIVE"
        assert record.rule_state == {}
        assert _defaulted_events(cid) == []


@pytest.mark.parametrize(
    ("collateral", "expect_pay"),
    [(10.0, True), (5.0, False)],
    ids=["composite-ok", "composite-pos-fail"],
)
def test_conditional_financing_composite_and_or_not_condition(
    room, collateral: float, expect_pay: bool
) -> None:
    svc = _service()
    bank = "bank:comp"
    buyer = "project:comp_buyer"
    carrier = "external:comp_carrier"
    _seed_account(bank, _wan(22))
    _seed_account(carrier, _wan(100))
    _seed_account(buyer, _wan(60), {"COLLATERAL": collateral})
    gate = _create_active(
        svc,
        title="composite credit gate",
        parties=[carrier, buyer],
        rules=[_rule("r_gate", transfers=[_transfer(carrier, buyer, _wan(1))])],
        creator=carrier,
    )
    svc.run_rules(contract_id=gate, actor_id=carrier)

    condition = {
        "op": "and",
        "args": [
            {"op": ">=", "left": _var(f"cash:{buyer}"), "right": _wan(50)},
            {"op": ">=", "left": _var(f"pos:{buyer}:COLLATERAL"), "right": 10},
            {
                "op": "or",
                "args": [
                    {"op": "==", "left": _var(f"contract.status:{gate}"), "right": "SETTLED"},
                    {"op": ">=", "left": _var(f"contract.runs:{gate}:r_gate"), "right": 1},
                ],
            },
            {
                "op": "not",
                "arg": {"op": "<", "left": _var("price:COLLATERAL"), "right": 10_000},
            },
        ],
    }
    buyer_before = _cash(buyer)
    bank_before = _cash(bank)
    cid = _create_active(
        svc,
        title="composite conditional financing",
        parties=[bank, buyer],
        rules=[
            _rule("r_finance", condition=condition, transfers=[_transfer(bank, buyer, _wan(18))])
        ],
        creator=bank,
    )
    svc.run_rules(contract_id=cid, actor_id=bank)

    rule_event = _rule_events(cid)[0]["payload"]
    if expect_pay:
        assert rule_event["executed"] is True
        assert _cash(buyer) == pytest.approx(buyer_before + _wan(18))
        assert _cash(bank) == pytest.approx(bank_before - _wan(18))
        assert get_contract_record(cid).status == "SETTLED"
    else:
        assert rule_event["executed"] is False
        assert rule_event["reason"] == "condition false"
        assert _cash(buyer) == pytest.approx(buyer_before)
        assert _cash(bank) == pytest.approx(bank_before)
        assert get_contract_record(cid).status == "ACTIVE"


def test_same_rule_quantity_expr_sees_pre_rule_cash_not_incoming_transfer(room) -> None:
    svc = _service()
    dave = "case:dave"
    carol = "case:carol"
    _seed_account(dave, _wan(10))
    _seed_account(carol, 0.0)

    rule = _rule(
        "r_swap",
        transfers=[
            _transfer(dave, carol, _wan(5)),
            # carol's cash is read while parsing this rule, before dave's 5 万 lands.
            _transfer(
                carol,
                dave,
                _expr("min", _wan(1), _var(f"cash:{carol}")),
            ),
        ],
    )
    cid = _create_active(
        svc,
        title="same-rule pre-state read",
        parties=[dave, carol],
        rules=[rule],
        default_policy=ALL_OR_NOTHING,
        creator=dave,
    )
    svc.run_rules(contract_id=cid, actor_id=dave)

    event_id = _event_id_for_rule(cid, "r_swap")
    # If carol could spend incoming money the second leg would pay 1 万 and the
    # ledger would contain 4 rows; instead only the first leg exists.
    _assert_ledger(
        event_id,
        [
            (dave, "CASH", "CASH", -_wan(5)),
            (carol, "CASH", "CASH", _wan(5)),
        ],
    )
    assert _cash(dave) == pytest.approx(_wan(5))
    assert _cash(carol) == pytest.approx(_wan(5))
    record = get_contract_record(cid)
    assert record.status == "SETTLED"
    assert record.rule_state["r_swap"]["runs"] == 1
    assert _defaulted_events(cid) == []


def test_same_rule_all_or_nothing_does_not_spend_incoming_money(room) -> None:
    svc = _service()
    dave = "case:dave2"
    carol = "case:carol2"
    _seed_account(dave, _wan(10))
    _seed_account(carol, 0.0)

    rule = _rule(
        "r_swap",
        transfers=[
            _transfer(dave, carol, _wan(5)),
            _transfer(carol, dave, _wan(1)),
        ],
    )
    cid = _create_active(
        svc,
        title="same-rule incoming cannot fund outgoing",
        parties=[dave, carol],
        rules=[rule],
        creator=dave,
    )
    svc.run_rules(contract_id=cid, actor_id=dave)

    # Even dave had 10 万, carol had 0 at pre-check time; the whole rule is
    # treated as unfunded (no half payment) and defaults.
    assert _all_ledger_rows() == []
    assert _cash(dave) == pytest.approx(_wan(10))
    assert _cash(carol) == pytest.approx(0.0)
    record = get_contract_record(cid)
    assert record.status == "DEFAULTED"
    assert record.rule_state["r_swap"]["runs"] == 1
    defaulted = _defaulted_events(cid)
    assert len(defaulted) == 1
    payload = defaulted[0]["payload"]
    assert payload["fill_ratio"] == pytest.approx(0.0)
    assert payload["shortfall_by_from"] == {
        dave: {"CASH:CASH": pytest.approx(_wan(5))},
        carol: {"CASH:CASH": pytest.approx(_wan(1))},
    }
    assert _settled_events(cid) == []


def test_later_rule_sees_earlier_rule_transfer_in_same_run_rules_call(room) -> None:
    svc = _service()
    erin = "case:erin"
    frank = "case:frank"
    gina = "case:gina"
    _seed_account(erin, 0.0)
    _seed_account(frank, _wan(10))
    _seed_account(gina, _wan(5))

    rules = [
        _rule("r_first", transfers=[_transfer(frank, erin, _wan(5))]),
        _rule(
            "r_second",
            condition={"op": ">=", "left": _var(f"cash:{erin}"), "right": _wan(5)},
            transfers=[
                _transfer(
                    erin,
                    gina,
                    _expr("min", _wan(2), _var(f"cash:{erin}")),
                )
            ],
        ),
    ]
    cid = _create_active(
        svc,
        title="later rule sees earlier transfer",
        parties=[erin, frank, gina],
        rules=rules,
        default_policy=ALL_OR_NOTHING,
        creator=frank,
    )
    svc.run_rules(contract_id=cid, actor_id=frank)

    # r_second's condition and min(...) both see erin = 5 万 moved by r_first.
    assert _cash(frank) == pytest.approx(_wan(5))
    assert _cash(erin) == pytest.approx(_wan(3))
    assert _cash(gina) == pytest.approx(_wan(7))
    record = get_contract_record(cid)
    assert record.status == "SETTLED"
    assert record.rule_state["r_first"]["runs"] == 1
    assert record.rule_state["r_second"]["runs"] == 1
    rule_payloads = [(e["payload"]["rule_id"], e["payload"]["executed"]) for e in _rule_events(cid)]
    assert rule_payloads == [("r_first", True), ("r_second", True)]
    second_event_id = _event_id_for_rule(cid, "r_second")
    _assert_ledger(
        second_event_id,
        [
            (erin, "CASH", "CASH", -_wan(2)),
            (gina, "CASH", "CASH", _wan(2)),
        ],
    )


def test_later_rule_sees_current_round_runs_saved_in_same_transaction(room) -> None:
    svc = _service()
    alice = "case:alice"
    bob = "case:bob"
    carol = "case:carol"
    _seed_account(alice, _wan(50))
    _seed_account(bob, 0.0)
    _seed_account(carol, 0.0)
    trigger_policy = {"run_rules": {"actor_scope": "ANY_PARTY", "execution_mode": "MANUAL"}}

    # The contract must reference its own id, so create it in DRAFT, amend the
    # terms through the real service and then sign/activate.
    cid = svc.create_contract(
        kind="RULES",
        title="self runs only visible next round",
        terms={"rules": [_rule("r_first", transfers=[_transfer(alice, bob, _wan(1))])]},
        parties=[alice, bob, carol],
        required_signers=[alice, bob, carol],
        actor_id=alice,
        trigger_policy=trigger_policy,
    )
    rules = [
        _rule("r_first", transfers=[_transfer(alice, bob, _wan(1))]),
        _rule(
            "r_second",
            condition={"op": ">=", "left": _var(f"contract.runs:{cid}:r_first"), "right": 1},
            transfers=[_transfer(alice, carol, _wan(1))],
        ),
    ]
    svc.update_contract_terms(contract_id=cid, terms={"rules": rules}, actor_id=alice)
    for party in (alice, bob, carol):
        svc.sign_contract(contract_id=cid, signer=party)
    svc.activate_contract(contract_id=cid, actor_id=alice)

    svc.run_rules(contract_id=cid, actor_id=alice)
    # contracts.py currently saves rule_state after each executed rule inside
    # the run_rules transaction, so r_second sees r_first's runs=1 immediately.
    # (Design 13 §2 only promised that a later rule "不一定" sees it; this test
    # fixes the current working-tree behavior rather than the earlier one.)
    record = get_contract_record(cid)
    assert record.status == "SETTLED"
    assert record.rule_state["r_first"]["runs"] == 1
    assert record.rule_state["r_second"]["runs"] == 1
    assert _cash(alice) == pytest.approx(_wan(48))
    assert _cash(bob) == pytest.approx(_wan(1))
    assert _cash(carol) == pytest.approx(_wan(1))
    round_events = [
        (e["payload"]["rule_id"], e["payload"]["executed"], e["payload"]["evaluated"], e["payload"]["reason"])
        for e in _rule_events(cid)
    ]
    assert round_events == [
        ("r_first", True, True, None),
        ("r_second", True, True, None),
    ]
    r1_ev = _event_id_for_rule(cid, "r_first")
    r2_ev = _event_id_for_rule(cid, "r_second")
    _assert_ledger(
        r1_ev,
        [(alice, "CASH", "CASH", -_wan(1)), (bob, "CASH", "CASH", _wan(1))],
    )
    _assert_ledger(
        r2_ev,
        [(alice, "CASH", "CASH", -_wan(1)), (carol, "CASH", "CASH", _wan(1))],
    )
    # Retry on a SETTLED contract is a silent no-op.
    events_after = _events(cid)
    svc.run_rules(contract_id=cid, actor_id=alice)
    assert _events(cid) == events_after
    assert _cash(alice) == pytest.approx(_wan(48))


# ===========================================================================
# 2. Independent loan: disbursement / purchase / repayment are separate
# ===========================================================================


def test_independent_loan_disbursement_purchase_and_repayment_are_separate_contracts(
    room,
) -> None:
    svc = _service()
    bank = "project:bank"
    buyer = "project:bluegold"
    seller = "external:seller"
    _seed_account(bank, _wan(22))
    _seed_account(buyer, _wan(100))
    _seed_account(seller, 0.0)

    # 1) independent disbursement: bank -> buyer 18 万
    loan_id = _create_active(
        svc,
        title="independent loan disbursement",
        parties=[bank, buyer],
        rules=[_rule("r_disburse", transfers=[_transfer(bank, buyer, _wan(18))])],
        default_policy=ALL_OR_NOTHING,
        creator=bank,
    )
    # 2) separate purchase: buyer -> seller 80 万 (not a bank payment to seller)
    purchase_id = _create_active(
        svc,
        title="separate purchase",
        parties=[buyer, seller],
        rules=[
            _rule(
                "r_buy",
                condition={"op": ">=", "left": _var(f"cash:{buyer}"), "right": _wan(80)},
                transfers=[_transfer(buyer, seller, _wan(80))],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=buyer,
    )
    # 3) separate repayment: due only after the loan contract actually settled
    repay_id = _create_active(
        svc,
        title="loan repayment",
        parties=[buyer, bank],
        rules=[
            _rule(
                "r_repay",
                condition={
                    "op": "==",
                    "left": _var(f"contract.status:{loan_id}"),
                    "right": "SETTLED",
                },
                transfers=[_transfer(buyer, bank, _wan(20))],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=buyer,
    )

    svc.run_rules(contract_id=loan_id, actor_id=bank)
    loan_ev = _event_id_for_rule(loan_id, "r_disburse")
    assert _cash(bank) == pytest.approx(_wan(4))
    assert _cash(buyer) == pytest.approx(_wan(118))
    assert _cash(seller) == pytest.approx(0.0)
    assert get_contract_record(loan_id).status == "SETTLED"
    # Disbursement succeeding does not execute or settle the other contracts.
    assert get_contract_record(purchase_id).status == "ACTIVE"
    assert get_contract_record(purchase_id).rule_state == {}
    assert get_contract_record(repay_id).status == "ACTIVE"
    assert get_contract_record(repay_id).rule_state == {}
    assert _ledger_for(loan_ev) != []

    svc.run_rules(contract_id=purchase_id, actor_id=buyer)
    purchase_ev = _event_id_for_rule(purchase_id, "r_buy")
    assert _cash(buyer) == pytest.approx(_wan(38))
    assert _cash(seller) == pytest.approx(_wan(80))
    assert _cash(bank) == pytest.approx(_wan(4))
    assert get_contract_record(purchase_id).status == "SETTLED"
    assert get_contract_record(repay_id).status == "ACTIVE"
    assert get_contract_record(repay_id).rule_state == {}

    svc.run_rules(contract_id=repay_id, actor_id=buyer)
    repay_ev = _event_id_for_rule(repay_id, "r_repay")
    assert _cash(buyer) == pytest.approx(_wan(18))
    assert _cash(bank) == pytest.approx(_wan(24))
    assert _cash(seller) == pytest.approx(_wan(80))
    assert get_contract_record(repay_id).status == "SETTLED"

    # Three independent economic events, each in its own contract event id.
    assert len({loan_ev, purchase_ev, repay_ev}) == 3
    _assert_ledger(
        loan_ev,
        [(bank, "CASH", "CASH", -_wan(18)), (buyer, "CASH", "CASH", _wan(18))],
    )
    _assert_ledger(
        purchase_ev,
        [(buyer, "CASH", "CASH", -_wan(80)), (seller, "CASH", "CASH", _wan(80))],
    )
    _assert_ledger(
        repay_ev,
        [(buyer, "CASH", "CASH", -_wan(20)), (bank, "CASH", "CASH", _wan(20))],
    )
    for cid, rule_id in ((loan_id, "r_disburse"), (purchase_id, "r_buy"), (repay_id, "r_repay")):
        record = get_contract_record(cid)
        assert record.status == "SETTLED"
        assert record.rule_state[rule_id]["runs"] == 1
        assert _settled_events(cid) == []


def test_repayment_obligation_survives_skipped_purchase_after_disbursement(room) -> None:
    svc = _service()
    bank = "case:bank_skip"
    buyer = "case:buyer_skip"
    seller = "case:seller_skip"
    _seed_account(bank, _wan(22))
    _seed_account(buyer, _wan(100))
    _seed_account(seller, 0.0)

    loan_id = _create_active(
        svc,
        title="disbursement",
        parties=[bank, buyer],
        rules=[_rule("r_disburse", transfers=[_transfer(bank, buyer, _wan(18))])],
        default_policy=ALL_OR_NOTHING,
        creator=bank,
    )
    purchase_id = _create_active(
        svc,
        title="purchase that will not be triggered",
        parties=[buyer, seller],
        rules=[
            _rule(
                "r_buy",
                condition={"op": ">=", "left": _var(f"cash:{seller}"), "right": _wan(1)},
                transfers=[_transfer(buyer, seller, _wan(80))],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=buyer,
    )
    repay_id = _create_active(
        svc,
        title="repayment after disbursement",
        parties=[buyer, bank],
        rules=[
            _rule(
                "r_repay",
                condition={
                    "op": "==",
                    "left": _var(f"contract.status:{loan_id}"),
                    "right": "SETTLED",
                },
                transfers=[_transfer(buyer, bank, _wan(20))],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=buyer,
    )

    svc.run_rules(contract_id=loan_id, actor_id=bank)
    svc.run_rules(contract_id=purchase_id, actor_id=buyer)

    # Purchase condition is false (seller still has 0), so no purchase happened.
    purchase_record = get_contract_record(purchase_id)
    assert purchase_record.status == "ACTIVE"
    assert purchase_record.rule_state == {}
    assert _cash(seller) == pytest.approx(0.0)
    assert _cash(buyer) == pytest.approx(_wan(118))
    purchase_event = _rule_events(purchase_id)[0]["payload"]
    assert purchase_event["executed"] is False
    assert purchase_event["reason"] == "condition false"

    # The loan was disbursed, so the independent repayment obligation still runs.
    svc.run_rules(contract_id=repay_id, actor_id=buyer)
    repay_ev = _event_id_for_rule(repay_id, "r_repay")
    assert _cash(buyer) == pytest.approx(_wan(98))
    assert _cash(bank) == pytest.approx(_wan(24))
    assert _cash(seller) == pytest.approx(0.0)
    assert get_contract_record(repay_id).status == "SETTLED"
    _assert_ledger(
        repay_ev,
        [(buyer, "CASH", "CASH", -_wan(20)), (bank, "CASH", "CASH", _wan(20))],
    )


def test_repayment_gate_does_not_deduct_when_loan_not_disbursed(room) -> None:
    svc = _service()
    bank = "case:bank_nodisb"
    buyer = "case:buyer_nodisb"
    _seed_account(bank, _wan(22))
    _seed_account(buyer, _wan(100))

    loan_id = _create_active(
        svc,
        title="loan conditional on bank funding",
        parties=[bank, buyer],
        rules=[
            _rule(
                "r_disburse",
                condition={"op": ">=", "left": _var(f"cash:{bank}"), "right": _wan(100)},
                transfers=[_transfer(bank, buyer, _wan(18))],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=bank,
    )
    repay_id = _create_active(
        svc,
        title="repayment gated on settled loan",
        parties=[buyer, bank],
        rules=[
            _rule(
                "r_repay",
                condition={
                    "op": "==",
                    "left": _var(f"contract.status:{loan_id}"),
                    "right": "SETTLED",
                },
                transfers=[_transfer(buyer, bank, _wan(20))],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=buyer,
    )

    # Repayment triggered before any disbursement: condition is false.
    svc.run_rules(contract_id=repay_id, actor_id=buyer)
    assert _cash(buyer) == pytest.approx(_wan(100))
    assert _cash(bank) == pytest.approx(_wan(22))
    assert _all_ledger_rows() == []
    assert get_contract_record(repay_id).status == "ACTIVE"
    assert get_contract_record(repay_id).rule_state == {}

    # Loan itself is skipped (bank 22 万 < 100 万); still no disbursement.
    svc.run_rules(contract_id=loan_id, actor_id=bank)
    loan_event = _rule_events(loan_id)[0]["payload"]
    assert loan_event["executed"] is False
    assert loan_event["reason"] == "condition false"
    assert get_contract_record(loan_id).status == "ACTIVE"
    assert get_contract_record(loan_id).rule_state == {}
    assert _cash(buyer) == pytest.approx(_wan(100))
    assert _cash(bank) == pytest.approx(_wan(22))

    # Retrying repayment still cannot deduct because no loan settled.
    svc.run_rules(contract_id=repay_id, actor_id=buyer)
    assert _cash(buyer) == pytest.approx(_wan(100))
    assert _cash(bank) == pytest.approx(_wan(22))
    assert _all_ledger_rows() == []
    repay_events = _rule_events(repay_id)
    assert [e["payload"]["executed"] for e in repay_events] == [False, False]
    assert [e["payload"]["reason"] for e in repay_events] == ["condition false", "condition false"]
    assert get_contract_record(repay_id).status == "ACTIVE"


def test_zero_payout_loan_is_settled_and_status_gate_still_deducts_repayment(room) -> None:
    svc = _service()
    bank = "case:bank_zero"
    buyer = "case:buyer_zero"
    _seed_account(bank, _wan(100))
    _seed_account(buyer, _wan(100))

    # "Top up bank funding to 100 万": bank already holds 100 万, so the
    # formula evaluates to 0, yet the once rule still executes and settles.
    loan_quantity = _expr(
        "min",
        _wan(18),
        _op("max", 0, _op("sub", _wan(100), _var(f"cash:{bank}"))),
    )
    loan_id = _create_active(
        svc,
        title="zero-payout loan (already at target)",
        parties=[bank, buyer],
        rules=[
            _rule(
                "r_disburse",
                condition=True,
                transfers=[_transfer(bank, buyer, loan_quantity)],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=bank,
    )

    svc.run_rules(contract_id=loan_id, actor_id=bank)
    loan_record = get_contract_record(loan_id)
    loan_event = _rule_events(loan_id)[0]["payload"]
    loan_ev_id = _event_id_for_rule(loan_id, "r_disburse")
    assert loan_event["evaluated"] is True
    assert loan_event["executed"] is True
    assert loan_event["reason"] is None
    assert loan_record.status == "SETTLED"
    assert loan_record.rule_state["r_disburse"]["runs"] == 1
    assert _ledger_for(loan_ev_id) == []
    assert _all_ledger_rows() == []
    assert _defaulted_events(loan_id) == []
    assert _settled_events(loan_id) == []
    assert _cash(buyer) == pytest.approx(_wan(100))
    assert _cash(bank) == pytest.approx(_wan(100))

    # A status-only repayment gate treats this zero-payout SETTLED loan as
    # disbursed and deducts 20 万 from the buyer who received nothing.
    repay_id = _create_active(
        svc,
        title="repayment gated only on loan status",
        parties=[buyer, bank],
        rules=[
            _rule(
                "r_repay",
                condition={
                    "op": "==",
                    "left": _var(f"contract.status:{loan_id}"),
                    "right": "SETTLED",
                },
                transfers=[_transfer(buyer, bank, _wan(20))],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=buyer,
    )
    svc.run_rules(contract_id=repay_id, actor_id=buyer)
    repay_ev = _event_id_for_rule(repay_id, "r_repay")
    assert _cash(buyer) == pytest.approx(_wan(80))
    assert _cash(bank) == pytest.approx(_wan(120))
    assert get_contract_record(repay_id).status == "SETTLED"
    _assert_ledger(
        repay_ev,
        [(buyer, "CASH", "CASH", -_wan(20)), (bank, "CASH", "CASH", _wan(20))],
    )
    # Confirmed facts: zero ledger rows for the loan vs. a 20 万 ledger leg for
    # repayment.  runs=1 and SETTLED for the loan prove neither payment.


# ===========================================================================
# 3. Direct payment to seller and atomic multi-asset groups
# ===========================================================================


def test_direct_payment_to_seller_same_group_does_not_route_loan_through_buyer(room) -> None:
    svc = _service()
    bank = "project:bank_dp"
    buyer = "project:bluegold_dp"
    seller = "external:seller_dp"
    logistics = "project:logistics_dp"
    _seed_account(bank, _wan(22))
    _seed_account(buyer, _wan(62))
    _seed_account(seller, 0.0)
    _seed_account(logistics, 0.0)

    # Entrusted payment: bank -> seller 18, buyer -> seller 62 in one group,
    # plus bank -> logistics 2 shipping fee.  Buyer never receives the 18.
    rule = _rule(
        "r_close",
        transfers=[
            _transfer(bank, seller, _wan(18)),
            _transfer(buyer, seller, _wan(62)),
            _transfer(bank, logistics, _wan(2)),
        ],
    )
    cid = _create_active(
        svc,
        title="entrusted direct payment to seller",
        parties=[bank, buyer, seller, logistics],
        rules=[rule],
        default_policy=ALL_OR_NOTHING,
        creator=bank,
    )
    svc.run_rules(contract_id=cid, actor_id=bank)

    event_id = _event_id_for_rule(cid, "r_close")
    assert _cash(bank) == pytest.approx(_wan(2))
    assert _cash(buyer) == pytest.approx(0.0)
    assert _cash(seller) == pytest.approx(_wan(80))
    assert _cash(logistics) == pytest.approx(_wan(2))
    _assert_ledger(
        event_id,
        [
            (bank, "CASH", "CASH", -_wan(18)),
            (seller, "CASH", "CASH", _wan(18)),
            (buyer, "CASH", "CASH", -_wan(62)),
            (seller, "CASH", "CASH", _wan(62)),
            (bank, "CASH", "CASH", -_wan(2)),
            (logistics, "CASH", "CASH", _wan(2)),
        ],
    )
    # Confirmed facts: buyer has no +18 万 leg anywhere; bank paid seller directly.
    assert all(not (row[0] == buyer and row[3] > 0) for row in _all_ledger_rows())
    record = get_contract_record(cid)
    assert record.status == "SETTLED"
    assert record.rule_state["r_close"]["runs"] == 1
    assert _defaulted_events(cid) == []


def test_direct_payment_group_does_not_half_pay_when_any_payer_short(room) -> None:
    svc = _service()
    bank = "project:bank_dp2"
    buyer = "project:bluegold_dp2"
    seller = "external:seller_dp2"
    logistics = "project:logistics_dp2"
    _seed_account(bank, _wan(22))
    _seed_account(buyer, _wan(61))  # 1 万 short of the 62 万 buyer leg
    _seed_account(seller, 0.0)
    _seed_account(logistics, 0.0)

    rule = _rule(
        "r_close",
        transfers=[
            _transfer(bank, seller, _wan(18)),
            _transfer(buyer, seller, _wan(62)),
            _transfer(bank, logistics, _wan(2)),
        ],
    )
    cid = _create_active(
        svc,
        title="direct payment with short buyer",
        parties=[bank, buyer, seller, logistics],
        rules=[rule],
        default_policy=ALL_OR_NOTHING,
        creator=bank,
    )
    svc.run_rules(contract_id=cid, actor_id=bank)

    # Even though the bank could cover its 20 万, the whole group pays nothing.
    assert _all_ledger_rows() == []
    assert _cash(bank) == pytest.approx(_wan(22))
    assert _cash(buyer) == pytest.approx(_wan(61))
    assert _cash(seller) == pytest.approx(0.0)
    assert _cash(logistics) == pytest.approx(0.0)
    record = get_contract_record(cid)
    assert record.status == "DEFAULTED"
    assert record.rule_state["r_close"]["runs"] == 1
    executed = _rule_events(cid)[0]["payload"]
    assert executed["executed"] is True
    defaulted = _defaulted_events(cid)
    assert len(defaulted) == 1
    payload = defaulted[0]["payload"]
    assert payload["fill_ratio"] == pytest.approx(0.0)
    assert payload["shortfall_by_from"] == {
        bank: {"CASH:CASH": pytest.approx(_wan(20))},
        buyer: {"CASH:CASH": pytest.approx(_wan(62))},
    }
    assert _settled_events(cid) == []


def test_atomic_cash_equity_exchange_moves_both_legs_or_neither(room) -> None:
    svc = _service()

    def swap_case(tag: str, buyer_cash: float, seller_shares: float):
        buyer = f"case:eq_buyer_{tag}"
        seller = f"case:eq_seller_{tag}"
        _seed_account(buyer, buyer_cash)
        _seed_account(seller, 0.0, {"BG-ASSET": seller_shares})
        rule = _rule(
            "r_swap",
            transfers=[
                _transfer(buyer, seller, _wan(10)),
                _transfer(seller, buyer, 5.0, asset_type="EQUITY", symbol="BG-ASSET"),
            ],
        )
        cid = _create_active(
            svc,
            title=f"cash-equity atomic swap ({tag})",
            parties=[buyer, seller],
            rules=[rule],
            default_policy=ALL_OR_NOTHING,
            creator=seller,
        )
        svc.run_rules(contract_id=cid, actor_id=seller)
        return buyer, seller, cid

    # Success: both cash and shares move.
    buyer, seller, cid = swap_case("ok", _wan(20), 10.0)
    event_id = _event_id_for_rule(cid, "r_swap")
    assert _cash(buyer) == pytest.approx(_wan(10))
    assert _positions(buyer) == {"BG-ASSET": 5.0}
    assert _cash(seller) == pytest.approx(_wan(10))
    assert _positions(seller) == {"BG-ASSET": 5.0}
    _assert_ledger(
        event_id,
        [
            (buyer, "CASH", "CASH", -_wan(10)),
            (seller, "CASH", "CASH", _wan(10)),
            (seller, "EQUITY", "BG-ASSET", -5.0),
            (buyer, "EQUITY", "BG-ASSET", 5.0),
        ],
    )
    assert get_contract_record(cid).status == "SETTLED"

    # Cash short: zero cash and zero equity move.
    buyer, seller, cid = swap_case("cash_short", _wan(5), 10.0)
    short_event_id = _event_id_for_rule(cid, "r_swap")
    assert _ledger_for(short_event_id) == []
    assert not [row for row in _all_ledger_rows() if row[0] in {buyer, seller}]
    assert _cash(buyer) == pytest.approx(_wan(5))
    assert _positions(buyer) == {}
    assert _cash(seller) == pytest.approx(0.0)
    assert _positions(seller) == {"BG-ASSET": 10.0}
    record = get_contract_record(cid)
    assert record.status == "DEFAULTED"
    assert record.rule_state["r_swap"]["runs"] == 1
    defaulted = _defaulted_events(cid)
    assert len(defaulted) == 1
    assert defaulted[0]["payload"]["fill_ratio"] == pytest.approx(0.0)
    assert defaulted[0]["payload"]["shortfall_by_from"] == {
        buyer: {"CASH:CASH": pytest.approx(_wan(10))},
        seller: {"EQUITY:BG-ASSET": pytest.approx(5.0)},
    }

    # Equity short: zero cash and zero equity move.
    buyer, seller, cid = swap_case("equity_short", _wan(20), 2.0)
    short_event_id = _event_id_for_rule(cid, "r_swap")
    assert _ledger_for(short_event_id) == []
    assert not [row for row in _all_ledger_rows() if row[0] in {buyer, seller}]
    assert _cash(buyer) == pytest.approx(_wan(20))
    assert _positions(buyer) == {}
    assert _cash(seller) == pytest.approx(0.0)
    assert _positions(seller) == {"BG-ASSET": 2.0}
    defaulted = _defaulted_events(cid)
    assert len(defaulted) == 1
    assert defaulted[0]["payload"]["fill_ratio"] == pytest.approx(0.0)
    assert defaulted[0]["payload"]["shortfall_by_from"] == {
        buyer: {"CASH:CASH": pytest.approx(_wan(10))},
        seller: {"EQUITY:BG-ASSET": pytest.approx(5.0)},
    }


def test_atomic_cash_right_exchange_moves_right_and_cash_only_together(room) -> None:
    svc = _service()
    buyer = "case:right_buyer"
    seller = "case:right_seller"
    other = "case:right_other"
    issuer = "case:right_issuer"
    _seed_account(buyer, _wan(100))
    _seed_account(seller, 0.0)
    _seed_account(other, _wan(100))
    _seed_account(issuer, _wan(100))
    cred = _new_credential_id("swap")
    _issue_slot(cred, holder=seller, issuer=issuer)

    rule = _rule(
        "r_swap",
        transfers=[
            _transfer(buyer, seller, _wan(50)),
            _transfer(seller, buyer, 1.0, asset_type="RIGHT", symbol=cred),
        ],
    )
    cid = _create_active(
        svc,
        title="cash-right atomic swap",
        parties=[buyer, seller],
        rules=[rule],
        default_policy=ALL_OR_NOTHING,
        creator=buyer,
    )
    svc.run_rules(contract_id=cid, actor_id=buyer)

    event_id = _event_id_for_rule(cid, "r_swap")
    assert _cash(buyer) == pytest.approx(_wan(50))
    assert _cash(seller) == pytest.approx(_wan(50))
    row = get_right_row(cred)
    assert row is not None
    assert row["holder_id"] == buyer
    assert row["status"] == "ACTIVE"
    assert row["version"] == 2
    _assert_ledger(
        event_id,
        [
            (buyer, "CASH", "CASH", -_wan(50)),
            (seller, "CASH", "CASH", _wan(50)),
            (seller, "RIGHT", cred, -1.0),
            (buyer, "RIGHT", cred, 1.0),
        ],
    )
    right_events = list_right_events(cred)
    assert [(e["event_type"], e["version"], e["from_holder"], e["to_holder"]) for e in right_events] == [
        ("ISSUED", 1, None, seller),
        ("TRANSFERRED", 2, seller, buyer),
    ]
    assert get_contract_record(cid).status == "SETTLED"

    # The old holder no longer owns the right: a second sale cannot take the
    # buyer's cash or move the right again.
    stale = _create_active(
        svc,
        title="stale right sale by previous holder",
        parties=[seller, other],
        rules=[
            _rule(
                "r_resell",
                transfers=[
                    _transfer(other, seller, _wan(50)),
                    _transfer(seller, other, 1.0, asset_type="RIGHT", symbol=cred),
                ],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=other,
    )
    svc.run_rules(contract_id=stale, actor_id=other)
    assert _all_ledger_rows() == _ledger_for(event_id)  # no new ledger rows
    assert _cash(other) == pytest.approx(_wan(100))
    assert _cash(seller) == pytest.approx(_wan(50))
    row = get_right_row(cred)
    assert row["holder_id"] == buyer
    assert row["version"] == 2
    assert len(list_right_events(cred)) == 2
    stale_record = get_contract_record(stale)
    assert stale_record.status == "DEFAULTED"
    assert stale_record.rule_state["r_resell"]["runs"] == 1
    assert _defaulted_events(stale)[0]["payload"]["shortfall_by_from"] == {
        other: {"CASH:CASH": pytest.approx(_wan(50))},
        seller: {"RIGHT:" + cred: pytest.approx(1.0)},
    }


@pytest.mark.parametrize(
    ("unavailable", "expected_status", "expected_version"),
    [
        ("expired", "EXPIRED", 2),
        ("consumed", "USED", 2),
        ("cancelled", "CANCELLED", 2),
        ("wrong_holder", "ACTIVE", 1),
    ],
)
def test_atomic_cash_right_exchange_defaults_without_moving_cash_when_right_unavailable(
    room, monkeypatch, unavailable: str, expected_status: str, expected_version: int
) -> None:
    svc = _service()
    buyer = f"case:rb_{unavailable}"
    seller = f"case:rs_{unavailable}"
    issuer = f"case:ri_{unavailable}"
    other_holder = f"case:ro_{unavailable}"
    _seed_account(buyer, _wan(100))
    _seed_account(seller, 0.0)
    _seed_account(issuer, _wan(100))
    _seed_account(other_holder, _wan(100))
    cred = _new_credential_id(unavailable)
    expires_at = FIXED_NOW + timedelta(seconds=5) if unavailable == "expired" else None
    _issue_slot(
        cred,
        holder=other_holder if unavailable == "wrong_holder" else seller,
        issuer=issuer,
        expires_at=expires_at,
    )
    if unavailable == "consumed":
        consume_credential(
            credential_id=cred,
            holder_id=seller,
            expected_version=1,
            event_id=f"consume-{uuid4().hex}",
            now=FIXED_NOW,
        )
    elif unavailable == "cancelled":
        cancel_credential(
            credential_id=cred,
            actor_id=issuer,
            expected_version=1,
            event_id=f"cancel-{uuid4().hex}",
            now=FIXED_NOW,
        )
    if unavailable == "expired":
        later = FIXED_NOW + timedelta(seconds=10)
        _set_now(monkeypatch, later)

    cid = _create_active(
        svc,
        title=f"cash-right swap with {unavailable} right",
        parties=[buyer, seller],
        rules=[
            _rule(
                "r_swap",
                transfers=[
                    _transfer(buyer, seller, _wan(50)),
                    _transfer(seller, buyer, 1.0, asset_type="RIGHT", symbol=cred),
                ],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=buyer,
    )
    svc.run_rules(contract_id=cid, actor_id=buyer)

    assert _all_ledger_rows() == []
    assert _cash(buyer) == pytest.approx(_wan(100))
    assert _cash(seller) == pytest.approx(0.0)
    record = get_contract_record(cid)
    assert record.status == "DEFAULTED"
    assert record.rule_state["r_swap"]["runs"] == 1
    executed = _rule_events(cid)[0]["payload"]
    assert executed["executed"] is True
    defaulted = _defaulted_events(cid)
    assert len(defaulted) == 1
    assert defaulted[0]["payload"]["fill_ratio"] == pytest.approx(0.0)
    assert defaulted[0]["payload"]["shortfall_by_from"] == {
        buyer: {"CASH:CASH": pytest.approx(_wan(50))},
        seller: {"RIGHT:" + cred: pytest.approx(1.0)},
    }
    assert _settled_events(cid) == []

    # Reading the right after expiry lazily records EXPIRED; other cases already
    # have their terminal status before the contract runs.
    now_for_read = FIXED_NOW + timedelta(seconds=10) if unavailable == "expired" else FIXED_NOW
    viewer = other_holder if unavailable == "wrong_holder" else seller
    view = get_credential(cred, viewer_id=viewer, at=now_for_read)
    assert view is not None
    assert view["status"] == expected_status
    assert view["version"] == expected_version
    expected_holder = other_holder if unavailable == "wrong_holder" else seller
    assert view["holder_id"] == expected_holder
    event_types = [e["event_type"] for e in list_right_events(cred)]
    if unavailable == "expired":
        assert event_types == ["ISSUED", "EXPIRED"]
    elif unavailable == "consumed":
        assert event_types == ["ISSUED", "USED"]
    elif unavailable == "cancelled":
        assert event_types == ["ISSUED", "CANCELLED"]
    else:
        assert event_types == ["ISSUED"]


def test_cash_right_combination_is_all_or_nothing_even_without_default_policy(room) -> None:
    svc = _service()
    buyer = "case:right_atomic_buyer"
    seller = "case:right_atomic_seller"
    issuer = "case:right_atomic_issuer"
    _seed_account(buyer, _wan(25))  # can cover only half of the 50 万 cash leg
    _seed_account(seller, 0.0)
    _seed_account(issuer, _wan(100))
    cred = _new_credential_id("right_atomic")
    _issue_slot(cred, holder=seller, issuer=issuer)

    # No default_policy: for pure cash legs min_fill_ratio defaults to 0 and
    # partial fills are possible (tested separately), but any rule containing a
    # RIGHT forces global_ratio to 0 when it is below 1.
    cid = _create_active(
        svc,
        title="cash-right without explicit default policy",
        parties=[buyer, seller],
        rules=[
            _rule(
                "r_swap",
                transfers=[
                    _transfer(buyer, seller, _wan(50)),
                    _transfer(seller, buyer, 1.0, asset_type="RIGHT", symbol=cred),
                ],
            )
        ],
        creator=buyer,
    )
    svc.run_rules(contract_id=cid, actor_id=buyer)

    event_id = _event_id_for_rule(cid, "r_swap")
    assert _ledger_for(event_id) == []
    assert _all_ledger_rows() == []
    assert _cash(buyer) == pytest.approx(_wan(25))
    assert _cash(seller) == pytest.approx(0.0)
    row = get_right_row(cred)
    assert row["holder_id"] == seller
    assert row["status"] == "ACTIVE"
    assert row["version"] == 1
    record = get_contract_record(cid)
    assert record.status == "DEFAULTED"
    assert record.rule_state["r_swap"]["runs"] == 1
    defaulted = _defaulted_events(cid)
    assert len(defaulted) == 1
    assert defaulted[0]["payload"]["fill_ratio"] == pytest.approx(0.0)
    assert defaulted[0]["payload"]["shortfall_by_from"] == {
        buyer: {"CASH:CASH": pytest.approx(_wan(50))},
        seller: {"RIGHT:" + cred: pytest.approx(1.0)},
    }


def test_right_transfer_lock_unlock_use_and_expiry_in_registry(room) -> None:
    buyer = "case:reg_buyer"
    seller = "case:reg_seller"
    issuer = "case:reg_issuer"
    _seed_account(buyer, _wan(10))
    _seed_account(seller, _wan(10))
    _seed_account(issuer, _wan(10))
    cred = _new_credential_id("registry")
    _issue_slot(cred, holder=seller, issuer=issuer)

    xfer_event = f"xfer-{uuid4().hex}"
    first = transfer_credential(
        credential_id=cred,
        from_holder=seller,
        to_holder=buyer,
        expected_version=1,
        event_id=xfer_event,
        now=FIXED_NOW,
    )
    assert first["version"] == 2
    retry = transfer_credential(
        credential_id=cred,
        from_holder=seller,
        to_holder=buyer,
        expected_version=1,
        event_id=xfer_event,
        now=FIXED_NOW,
    )
    assert retry["idempotent"] is True
    assert retry["version"] == 2
    with pytest.raises(RightVersionError):
        transfer_credential(
            credential_id=cred,
            from_holder=buyer,
            to_holder=seller,
            expected_version=1,
            event_id=f"stale-{uuid4().hex}",
            now=FIXED_NOW,
        )

    locked = lock_credential(
        credential_id=cred,
        holder_id=buyer,
        locked_by=seller,
        expected_version=2,
        event_id=f"lock-{uuid4().hex}",
        now=FIXED_NOW,
    )
    assert locked["version"] == 3
    assert verify_credential(cred, holder_id=buyer, at=FIXED_NOW)["reason"] == "LOCKED"
    with pytest.raises(RightUnavailableError):
        consume_credential(
            credential_id=cred,
            holder_id=buyer,
            expected_version=3,
            event_id=f"consume-locked-{uuid4().hex}",
            now=FIXED_NOW,
        )
    unlocked = unlock_credential(
        credential_id=cred,
        holder_id=buyer,
        expected_version=3,
        event_id=f"unlock-{uuid4().hex}",
        now=FIXED_NOW,
    )
    assert unlocked["version"] == 4
    used = consume_credential(
        credential_id=cred,
        holder_id=buyer,
        expected_version=4,
        event_id=f"use-{uuid4().hex}",
        now=FIXED_NOW,
    )
    assert used["version"] == 5
    with pytest.raises(RightUnavailableError):
        consume_credential(
            credential_id=cred,
            holder_id=buyer,
            expected_version=5,
            event_id=f"use-again-{uuid4().hex}",
            now=FIXED_NOW,
        )
    assert [e["event_type"] for e in list_right_events(cred)] == [
        "ISSUED",
        "TRANSFERRED",
        "LOCKED",
        "UNLOCKED",
        "USED",
    ]

    # Expiry boundary is verified lazily and blocks transfer/verification.
    expiring = _new_credential_id("registry_exp")
    _issue_slot(expiring, holder=seller, issuer=issuer, expires_at=FIXED_NOW + timedelta(seconds=5))
    later = FIXED_NOW + timedelta(seconds=10)
    assert verify_credential(expiring, holder_id=seller, at=later) == {
        "valid": False,
        "reason": "EXPIRED",
        "credential_id": expiring,
        "version": 2,
    }
    assert get_right_row(expiring)["status"] == "EXPIRED"
    with pytest.raises(RightUnavailableError):
        transfer_credential(
            credential_id=expiring,
            from_holder=seller,
            to_holder=buyer,
            expected_version=2,
            event_id=f"expired-xfer-{uuid4().hex}",
            now=later,
        )
    assert [e["event_type"] for e in list_right_events(expiring)] == ["ISSUED", "EXPIRED"]


def test_locked_right_is_blocked_by_both_rights_service_and_contract(room) -> None:
    svc = _service()
    buyer = "case:lock_buyer"
    seller = "case:lock_seller"
    issuer = "case:lock_issuer"
    _seed_account(buyer, _wan(100))
    _seed_account(seller, 0.0)
    _seed_account(issuer, _wan(100))
    cred = _new_credential_id("lock")
    _issue_slot(cred, holder=seller, issuer=issuer)

    lock_credential(
        credential_id=cred,
        holder_id=seller,
        locked_by=buyer,
        expected_version=1,
        event_id=f"lock-{uuid4().hex}",
        now=FIXED_NOW,
    )
    assert verify_credential(cred, holder_id=seller, at=FIXED_NOW)["reason"] == "LOCKED"
    with pytest.raises(RightUnavailableError):
        consume_credential(
            credential_id=cred,
            holder_id=seller,
            expected_version=2,
            event_id=f"consume-locked-{uuid4().hex}",
            now=FIXED_NOW,
        )
    with pytest.raises(RightUnavailableError):
        transfer_credential(
            credential_id=cred,
            from_holder=seller,
            to_holder=buyer,
            expected_version=2,
            event_id=f"transfer-locked-{uuid4().hex}",
            now=FIXED_NOW,
        )
    assert get_right_row(cred)["version"] == 2
    assert get_right_row(cred)["status"] == "LOCKED"

    # The contract path also treats LOCKED as unavailable: no cash, no right,
    # no partial fill, and the attempt is a business default.
    cid = _create_active(
        svc,
        title="contract transfer of locked right",
        parties=[buyer, seller],
        rules=[
            _rule(
                "r_swap",
                transfers=[
                    _transfer(buyer, seller, _wan(50)),
                    _transfer(seller, buyer, 1.0, asset_type="RIGHT", symbol=cred),
                ],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=buyer,
    )
    svc.run_rules(contract_id=cid, actor_id=buyer)

    assert _cash(buyer) == pytest.approx(_wan(100))
    assert _cash(seller) == pytest.approx(0.0)
    row = get_right_row(cred)
    assert row["holder_id"] == seller
    assert row["status"] == "LOCKED"
    assert row["version"] == 2
    assert _all_ledger_rows() == []
    right_events = list_right_events(cred)
    assert [e["event_type"] for e in right_events] == ["ISSUED", "LOCKED"]
    assert get_contract_record(cid).status == "DEFAULTED"


# ===========================================================================
# 4. Guarantee formula, shortfall and priority behavior
# ===========================================================================


def _guarantee_rule(pool: str, bank: str, seller: str, rule_id: str = "r_settle") -> dict:
    main_quantity = _expr("min", _wan(20), _var(f"cash:{pool}"))
    guarantee_quantity = _expr(
        "min",
        _wan(4),
        _op("max", 0, _op("sub", _wan(20), _var(f"cash:{pool}"))),
    )
    return _rule(
        rule_id,
        transfers=[
            _transfer(pool, seller, main_quantity),
            _transfer(bank, seller, guarantee_quantity),
        ],
    )


@pytest.mark.parametrize(
    ("pool_wan", "expected_main", "expected_guarantee", "expected_residue"),
    [
        (12, 12, 4, 0),
        (16, 16, 4, 0),
        (19, 19, 1, 0),
        (20, 20, 0, 0),
        (28, 20, 0, 8),
    ],
    ids=["pool-12", "pool-16", "pool-19", "pool-20", "pool-28"],
)
def test_guarantee_formula_table_on_real_engine(
    room,
    pool_wan: int,
    expected_main: int,
    expected_guarantee: int,
    expected_residue: int,
) -> None:
    svc = _service()
    pool = f"proj:pool_{pool_wan}"
    bank = f"proj:bank_{pool_wan}"
    seller = f"ext:seller_{pool_wan}"
    _seed_account(pool, _wan(pool_wan))
    _seed_account(bank, _wan(22))
    _seed_account(seller, 0.0)

    cid = _create_active(
        svc,
        title=f"guarantee formula pool={pool_wan}万",
        parties=[pool, bank, seller],
        rules=[_guarantee_rule(pool, bank, seller)],
        creator=bank,
    )
    svc.run_rules(contract_id=cid, actor_id=bank)

    total_received = expected_main + expected_guarantee
    event_id = _event_id_for_rule(cid, "r_settle")
    assert _cash(pool) == pytest.approx(_wan(expected_residue))
    assert _cash(bank) == pytest.approx(_wan(22 - expected_guarantee))
    assert _cash(seller) == pytest.approx(_wan(total_received))
    expected_ledger = [
        (pool, "CASH", "CASH", -_wan(expected_main)),
        (seller, "CASH", "CASH", _wan(expected_main)),
    ]
    if expected_guarantee:
        expected_ledger += [
            (bank, "CASH", "CASH", -_wan(expected_guarantee)),
            (seller, "CASH", "CASH", _wan(expected_guarantee)),
        ]
    _assert_ledger(event_id, expected_ledger)
    record = get_contract_record(cid)
    assert record.status == "SETTLED"
    assert record.rule_state["r_settle"]["runs"] == 1
    executed = _rule_events(cid)[0]["payload"]
    assert executed["executed"] is True
    # No default is recorded even when actual received < the 20 万 target: the
    # formula obligation (main+top-up) was fulfilled; SETTLED is not full target.
    assert _defaulted_events(cid) == []
    assert _settled_events(cid) == []
    target = _wan(20)
    shortfall_vs_target = target - _wan(total_received)
    assert shortfall_vs_target == pytest.approx(
        _wan(4) if pool_wan == 12 else 0.0
    )
    assert _wan(total_received) == pytest.approx(_wan(16 if pool_wan == 12 else 20))
    # The formula gap creates no debt or new contract; there are no ledger legs
    # for the 4 万 gap.
    assert all(not (row[0] == seller and row[3] < 0) for row in _all_ledger_rows())
    count = get_connection().execute("SELECT COUNT(*) AS n FROM contracts").fetchone()["n"]
    assert count == 1


def test_guarantee_shortfall_does_not_create_or_settle_independent_original_debt(room) -> None:
    svc = _service()
    pool = "case:debt_pool"
    bank = "case:debt_bank"
    seller = "case:debt_seller"
    _seed_account(pool, _wan(12))
    _seed_account(bank, _wan(22))
    _seed_account(seller, 0.0)

    # Independent original obligation contract: 20 万 from pool to seller.
    # It is signed and active but not triggered; it is NOT created by or tied
    # to the guarantee contract.
    debt_id = _create_active(
        svc,
        title="independent original debt 20 万",
        parties=[pool, seller],
        rules=[_rule("r_debt", transfers=[_transfer(pool, seller, _wan(20))])],
        default_policy=ALL_OR_NOTHING,
        creator=pool,
    )
    debt_before = get_contract_record(debt_id)
    assert debt_before.status == "ACTIVE"
    assert debt_before.rule_state == {}
    assert get_connection().execute("SELECT COUNT(*) AS n FROM contracts").fetchone()["n"] == 1

    guarantee_id = _create_active(
        svc,
        title="guarantee formula with separate original debt",
        parties=[pool, bank, seller],
        rules=[_guarantee_rule(pool, bank, seller)],
        creator=bank,
    )
    svc.run_rules(contract_id=guarantee_id, actor_id=bank)

    event_id = _event_id_for_rule(guarantee_id, "r_settle")
    assert _cash(seller) == pytest.approx(_wan(16))
    assert _cash(pool) == pytest.approx(0.0)
    assert _cash(bank) == pytest.approx(_wan(18))
    # Formula obligation from terms: main 12 万 + guarantee 4 万 = 16 万.
    assert _ledger_for(event_id) == [
        (pool, "CASH", "CASH", -_wan(12)),
        (seller, "CASH", "CASH", _wan(12)),
        (bank, "CASH", "CASH", -_wan(4)),
        (seller, "CASH", "CASH", _wan(4)),
    ]
    assert _cash(seller) == pytest.approx(_wan(16))
    # Confirmed facts: 16 万 actually credited; no 4 万 leg, no new contract.
    assert sum(row[3] for row in _ledger_for(event_id) if row[0] == seller) == pytest.approx(_wan(16))
    assert get_connection().execute("SELECT COUNT(*) AS n FROM contracts").fetchone()["n"] == 2
    # Independent original debt is untouched: still ACTIVE, runs empty, terms 20 万.
    debt_after = get_contract_record(debt_id)
    assert debt_after.status == "ACTIVE"
    assert debt_after.rule_state == {}
    assert json.loads(debt_after.terms_json)["rules"][0]["actions"]["transfers"][0]["quantity"] == _wan(20)
    assert _defaulted_events(debt_id) == []
    assert _settled_events(debt_id) == []
    # Guarantee contract itself is SETTLED with no default event; the 4 万 gap
    # between target 20 万 and actual 16 万 exists only as arithmetic on terms
    # vs ledger, not as an automatic debt.
    guarantee_record = get_contract_record(guarantee_id)
    assert guarantee_record.status == "SETTLED"
    assert _defaulted_events(guarantee_id) == []
    assert _settled_events(guarantee_id) == []
    # Every ledger row in the room belongs to this guarantee event; no hidden
    # debt or top-up leg exists outside the two formula transfers.
    assert _all_ledger_rows() == _ledger_for(event_id)
    target, actual = _wan(20), _cash(seller)
    assert target - actual == pytest.approx(_wan(4))


def test_guarantee_with_underfunded_guarantor_scales_main_payment_proportionally(room) -> None:
    svc = _service()
    pool = "case:low_pool"
    bank = "case:low_bank"
    seller = "case:low_seller"
    _seed_account(pool, _wan(12))
    _seed_account(bank, _wan(1))  # guarantor can only cover 1 of the 4 万 top-up
    _seed_account(seller, 0.0)

    # Exact 设计13 §3 formula in one rule, no default_policy (engine default
    # min_fill_ratio = 0 lets the group scale proportionally).
    cid = _create_active(
        svc,
        title="guarantee with 1 万 guarantor (proportional)",
        parties=[pool, bank, seller],
        rules=[_guarantee_rule(pool, bank, seller)],
        creator=bank,
    )
    svc.run_rules(contract_id=cid, actor_id=bank)

    event_id = _event_id_for_rule(cid, "r_settle")
    # Required main=12 万, guarantee=4 万; bank ratio 1/4 = 0.25 => whole group
    # scaled by 0.25: main becomes 3 万 (suppressed from 12), guarantee 1 万.
    assert _cash(seller) == pytest.approx(_wan(4))
    assert _cash(pool) == pytest.approx(_wan(9))
    assert _cash(bank) == pytest.approx(0.0)
    _assert_ledger(
        event_id,
        [
            (pool, "CASH", "CASH", -_wan(3)),
            (seller, "CASH", "CASH", _wan(3)),
            (bank, "CASH", "CASH", -_wan(1)),
            (seller, "CASH", "CASH", _wan(1)),
        ],
    )
    record = get_contract_record(cid)
    assert record.status == "DEFAULTED"
    assert record.rule_state["r_settle"]["runs"] == 1
    defaulted = _defaulted_events(cid)
    assert len(defaulted) == 1
    payload = defaulted[0]["payload"]
    assert payload["fill_ratio"] == pytest.approx(0.25)
    assert payload["shortfall_by_from"] == {
        pool: {"CASH:CASH": pytest.approx(_wan(9))},
        bank: {"CASH:CASH": pytest.approx(_wan(3))},
    }


def test_guarantee_with_underfunded_guarantor_and_all_or_nothing_pays_nothing(room) -> None:
    svc = _service()
    pool = "case:aon_pool"
    bank = "case:aon_bank"
    seller = "case:aon_seller"
    _seed_account(pool, _wan(12))
    _seed_account(bank, _wan(1))
    _seed_account(seller, 0.0)

    cid = _create_active(
        svc,
        title="guarantee with 1 万 guarantor (all-or-nothing)",
        parties=[pool, bank, seller],
        rules=[_guarantee_rule(pool, bank, seller)],
        default_policy=ALL_OR_NOTHING,
        creator=bank,
    )
    svc.run_rules(contract_id=cid, actor_id=bank)

    # Global ratio 1/4 < min_fill_ratio 1.0 => zero fill: even the fully funded
    # main 12 万 is not paid, and no half payment occurs.
    assert _all_ledger_rows() == []
    assert _cash(pool) == pytest.approx(_wan(12))
    assert _cash(bank) == pytest.approx(_wan(1))
    assert _cash(seller) == pytest.approx(0.0)
    record = get_contract_record(cid)
    assert record.status == "DEFAULTED"
    assert record.rule_state["r_settle"]["runs"] == 1
    defaulted = _defaulted_events(cid)
    assert len(defaulted) == 1
    assert defaulted[0]["payload"]["fill_ratio"] == pytest.approx(0.0)
    assert defaulted[0]["payload"]["shortfall_by_from"] == {
        pool: {"CASH:CASH": pytest.approx(_wan(12))},
        bank: {"CASH:CASH": pytest.approx(_wan(4))},
    }


def test_priority_alternative_guarantee_first_split_rules_redefines_guarantee(room) -> None:
    svc = _service()

    def split_rules(pool: str, bank: str, seller: str) -> list[dict]:
        guarantee_quantity = _expr(
            "min",
            _wan(4),
            _op("max", 0, _op("sub", _wan(20), _var(f"cash:{pool}"))),
            _var(f"cash:{bank}"),
        )
        main_quantity = _expr("min", _wan(20), _var(f"cash:{pool}"))
        return [
            _rule(
                "r_guarantee",
                transfers=[_transfer(bank, seller, guarantee_quantity)],
            ),
            _rule("r_main", transfers=[_transfer(pool, seller, main_quantity)]),
        ]

    # Solvent guarantor: the split order reproduces the design table row 12->16.
    pool1, bank1, seller1 = "case:split_pool1", "case:split_bank1", "case:split_seller1"
    _seed_account(pool1, _wan(12))
    _seed_account(bank1, _wan(22))
    _seed_account(seller1, 0.0)
    cid1 = _create_active(
        svc,
        title="priority split, solvent guarantor",
        parties=[pool1, bank1, seller1],
        rules=split_rules(pool1, bank1, seller1),
        default_policy=ALL_OR_NOTHING,
        creator=bank1,
    )
    svc.run_rules(contract_id=cid1, actor_id=bank1)
    assert _cash(seller1) == pytest.approx(_wan(16))
    assert _cash(pool1) == pytest.approx(0.0)
    assert _cash(bank1) == pytest.approx(_wan(18))
    assert get_contract_record(cid1).status == "SETTLED"

    # Underfunded guarantor (1 万): priority is preserved (main pays 12, not 3
    # or 0), but the guarantee leg is capped at 1 万, the obligation is redefined
    # by adding cash:bank, and no default event records the 3 万 guarantee gap.
    pool2, bank2, seller2 = "case:split_pool2", "case:split_bank2", "case:split_seller2"
    _seed_account(pool2, _wan(12))
    _seed_account(bank2, _wan(1))
    _seed_account(seller2, 0.0)
    cid2 = _create_active(
        svc,
        title="priority split, underfunded guarantor",
        parties=[pool2, bank2, seller2],
        rules=split_rules(pool2, bank2, seller2),
        default_policy=ALL_OR_NOTHING,
        creator=bank2,
    )
    svc.run_rules(contract_id=cid2, actor_id=bank2)
    guarantee_ev = _event_id_for_rule(cid2, "r_guarantee")
    main_ev = _event_id_for_rule(cid2, "r_main")
    assert _cash(seller2) == pytest.approx(_wan(13))  # 1 万 guarantee + 12 万 main
    assert _cash(pool2) == pytest.approx(0.0)
    assert _cash(bank2) == pytest.approx(0.0)
    _assert_ledger(
        guarantee_ev,
        [(bank2, "CASH", "CASH", -_wan(1)), (seller2, "CASH", "CASH", _wan(1))],
    )
    _assert_ledger(
        main_ev,
        [(pool2, "CASH", "CASH", -_wan(12)), (seller2, "CASH", "CASH", _wan(12))],
    )
    record2 = get_contract_record(cid2)
    assert record2.status == "SETTLED"  # no default signal for underfunded guarantor
    assert record2.rule_state == {
        "r_guarantee": {"runs": 1, "last_run_at": FIXED_NOW_ISO},
        "r_main": {"runs": 1, "last_run_at": FIXED_NOW_ISO},
    }
    assert _defaulted_events(cid2) == []
    assert _settled_events(cid2) == []
    # Loss relative to both the original 20 万 target and the §3 table row:
    # 16 万 would have been paid under the uncapped formula; 7 万 remains short.
    assert _wan(20) - _cash(seller2) == pytest.approx(_wan(7))
    assert _cash(seller2) < _wan(16)


# ===========================================================================
# 5. Fixed indemnity, fixed pool, manual once, RIGHT boundaries, failures
# ===========================================================================


def test_fixed_conditional_indemnity_pays_fixed_amount_only_when_condition_holds(room) -> None:
    svc = _service()

    # A) Parametric condition: insured project cash below 10 万 triggers a fixed
    # 6 万 payout.
    insurer = "case:insurer"
    insured = "case:insured_low"
    beneficiary = "case:beneficiary"
    _seed_account(insurer, _wan(100))
    _seed_account(insured, _wan(8))
    _seed_account(beneficiary, 0.0)
    cid = _create_active(
        svc,
        title="fixed indemnity on cash below 10 万",
        parties=[insurer, insured, beneficiary],
        rules=[
            _rule(
                "r_indemnity",
                condition={"op": "<", "left": _var(f"cash:{insured}"), "right": _wan(10)},
                transfers=[_transfer(insurer, beneficiary, _wan(6))],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=insurer,
    )
    svc.run_rules(contract_id=cid, actor_id=insurer)
    event_id = _event_id_for_rule(cid, "r_indemnity")
    assert _cash(beneficiary) == pytest.approx(_wan(6))
    assert _cash(insurer) == pytest.approx(_wan(94))
    _assert_ledger(
        event_id,
        [(insurer, "CASH", "CASH", -_wan(6)), (beneficiary, "CASH", "CASH", _wan(6))],
    )
    assert get_contract_record(cid).status == "SETTLED"

    # B) Same terms when cash is 12 万 (>= 10 万): no payout, no run counted.
    insurer2 = "case:insurer2"
    insured2 = "case:insured_high"
    beneficiary2 = "case:beneficiary2"
    _seed_account(insurer2, _wan(100))
    _seed_account(insured2, _wan(12))
    _seed_account(beneficiary2, 0.0)
    cid2 = _create_active(
        svc,
        title="fixed indemnity condition false",
        parties=[insurer2, insured2, beneficiary2],
        rules=[
            _rule(
                "r_indemnity",
                condition={"op": "<", "left": _var(f"cash:{insured2}"), "right": _wan(10)},
                transfers=[_transfer(insurer2, beneficiary2, _wan(6))],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=insurer2,
    )
    svc.run_rules(contract_id=cid2, actor_id=insurer2)
    payload = _rule_events(cid2)[0]["payload"]
    assert payload["evaluated"] is True
    assert payload["executed"] is False
    assert payload["reason"] == "condition false"
    assert _cash(beneficiary2) == pytest.approx(0.0)
    assert _cash(insurer2) == pytest.approx(_wan(100))
    assert not [row for row in _all_ledger_rows() if row[0] in {insurer2, insured2, beneficiary2}]
    record2 = get_contract_record(cid2)
    assert record2.status == "ACTIVE"
    assert record2.rule_state == {}
    assert _defaulted_events(cid2) == []

    # C) Verifiable event trigger: a separate debt contract defaults with zero
    # paid; the fixed 6 万 indemnity is conditioned on its DEFAULTED status.
    borrower = "case:ind_borrower"
    lender = "case:ind_lender"
    insurer3 = "case:ind_insurer"
    operator = "case:ind_operator"
    _seed_account(borrower, 0.0)
    _seed_account(lender, 0.0)
    _seed_account(insurer3, _wan(100))
    _seed_account(operator, _wan(10))
    event_contract = _create_active(
        svc,
        title="debt event that defaults with zero paid",
        # operator is a solvent party so that triggering the default does not
        # refresh the zero-cash lender into BANKRUPT before the indemnity signs.
        parties=[borrower, lender, operator],
        rules=[
            _rule(
                "r_debt",
                condition=True,
                transfers=[_transfer(borrower, lender, _wan(10))],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=operator,
    )
    svc.run_rules(contract_id=event_contract, actor_id=operator)
    event_record = get_contract_record(event_contract)
    assert event_record.status == "DEFAULTED"
    assert event_record.rule_state["r_debt"]["runs"] == 1
    event_default = _defaulted_events(event_contract)
    assert len(event_default) == 1
    assert event_default[0]["payload"]["fill_ratio"] == pytest.approx(0.0)
    assert _ledger_for(_event_id_for_rule(event_contract, "r_debt")) == []

    indemnity = _create_active(
        svc,
        title="fixed indemnity triggered by DEFAULTED status",
        parties=[insurer3, lender],
        rules=[
            _rule(
                "r_indemnity",
                condition={
                    "op": "==",
                    "left": _var(f"contract.status:{event_contract}"),
                    "right": "DEFAULTED",
                },
                # Fixed 6 万 composed with add: 4 万 + 2 万.
                transfers=[_transfer(insurer3, lender, _expr("add", _wan(4), _wan(2)))],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=insurer3,
    )
    svc.run_rules(contract_id=indemnity, actor_id=insurer3)
    indemnity_ev = _event_id_for_rule(indemnity, "r_indemnity")
    assert _cash(lender) == pytest.approx(_wan(6))
    assert _cash(insurer3) == pytest.approx(_wan(94))
    _assert_ledger(
        indemnity_ev,
        [(insurer3, "CASH", "CASH", -_wan(6)), (lender, "CASH", "CASH", _wan(6))],
    )
    assert get_contract_record(indemnity).status == "SETTLED"
    # Confirmed facts: debt paid 0 (DEFAULTED, fill 0) and indemnity paid 6.
    # The remaining 4 万 of the 10 万 debt is not automatically created/paid.
    assert _wan(10) - _cash(lender) == pytest.approx(_wan(4))


def test_fixed_pool_revenue_allocation_and_account_isolation(room) -> None:
    svc = _service()
    payer = "external:repayment"
    pool = "project:pool"
    operating = "project:operating"
    bank = "project:bank_alloc"
    supplier = "external:supplier"
    _seed_account(payer, _wan(88))
    _seed_account(pool, 0.0)
    _seed_account(operating, _wan(50))
    _seed_account(bank, 0.0)
    _seed_account(supplier, 0.0)

    # Inflow 88 万 into the dedicated pool account.
    inflow_id = _create_active(
        svc,
        title="project revenue inflow into dedicated pool",
        parties=[payer, pool],
        rules=[_rule("r_inflow", transfers=[_transfer(payer, pool, _wan(88))])],
        default_policy=ALL_OR_NOTHING,
        creator=payer,
    )
    svc.run_rules(contract_id=inflow_id, actor_id=payer)
    assert _cash(pool) == pytest.approx(_wan(88))
    assert _cash(payer) == pytest.approx(0.0)
    assert _cash(operating) == pytest.approx(_wan(50))

    # Fixed waterfall from the pool, not from the operating account.
    allocation_id = _create_active(
        svc,
        title="fixed pool allocation: bank then supplier",
        parties=[pool, bank, supplier],
        rules=[
            _rule(
                "r_bank",
                condition={"op": ">=", "left": _var(f"cash:{pool}"), "right": _wan(20)},
                transfers=[_transfer(pool, bank, _wan(20))],
            ),
            _rule(
                "r_supplier",
                condition={"op": ">=", "left": _var(f"cash:{pool}"), "right": _wan(10)},
                transfers=[_transfer(pool, supplier, _wan(10))],
            ),
        ],
        default_policy=ALL_OR_NOTHING,
        creator=pool,
    )
    svc.run_rules(contract_id=allocation_id, actor_id=bank)

    allocation_ev = _event_id_for_rule(allocation_id, "r_bank")
    # Both rules share one run's events; r_bank's settlement id identifies the
    # first leg and r_supplier's the second.
    supplier_ev = _event_id_for_rule(allocation_id, "r_supplier")
    assert _cash(pool) == pytest.approx(_wan(58))
    assert _cash(bank) == pytest.approx(_wan(20))
    assert _cash(supplier) == pytest.approx(_wan(10))
    assert _cash(operating) == pytest.approx(_wan(50))
    _assert_ledger(
        allocation_ev,
        [(pool, "CASH", "CASH", -_wan(20)), (bank, "CASH", "CASH", _wan(20))],
    )
    _assert_ledger(
        supplier_ev,
        [(pool, "CASH", "CASH", -_wan(10)), (supplier, "CASH", "CASH", _wan(10))],
    )
    allocation_record = get_contract_record(allocation_id)
    assert allocation_record.status == "SETTLED"
    assert allocation_record.rule_state["r_bank"]["runs"] == 1
    assert allocation_record.rule_state["r_supplier"]["runs"] == 1
    assert _defaulted_events(allocation_id) == []

    # Account isolation: an empty fixed pool cannot borrow from the operating
    # account, and cash sitting in operating cannot satisfy a pool condition.
    pool2 = "project:pool_empty"
    operating2 = "project:operating2"
    bank2 = "project:bank_alloc2"
    _seed_account(pool2, 0.0)
    _seed_account(operating2, _wan(50))
    _seed_account(bank2, 0.0)
    gated = _create_active(
        svc,
        title="condition reads only empty fixed pool",
        parties=[operating2, bank2],
        rules=[
            _rule(
                "r_gate",
                condition={"op": ">=", "left": _var(f"cash:{pool2}"), "right": _wan(20)},
                transfers=[_transfer(operating2, bank2, _wan(20))],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=operating2,
    )
    svc.run_rules(contract_id=gated, actor_id=operating2)
    assert _rule_events(gated)[0]["payload"]["executed"] is False
    assert _rule_events(gated)[0]["payload"]["reason"] == "condition false"
    assert _cash(operating2) == pytest.approx(_wan(50))
    assert _cash(bank2) == pytest.approx(0.0)
    assert get_contract_record(gated).status == "ACTIVE"
    assert get_contract_record(gated).rule_state == {}

    unfunded = _create_active(
        svc,
        title="pool cannot pull funds from operating account",
        parties=[pool2, bank2],
        rules=[_rule("r_pay", transfers=[_transfer(pool2, bank2, _wan(20))])],
        default_policy=ALL_OR_NOTHING,
        creator=pool2,
    )
    svc.run_rules(contract_id=unfunded, actor_id=pool2)
    assert _cash(pool2) == pytest.approx(0.0)
    assert _cash(operating2) == pytest.approx(_wan(50))
    assert _cash(bank2) == pytest.approx(0.0)
    assert not [row for row in _all_ledger_rows() if row[0] in {pool2, operating2, bank2}]
    record = get_contract_record(unfunded)
    assert record.status == "DEFAULTED"
    assert record.rule_state["r_pay"]["runs"] == 1
    assert _defaulted_events(unfunded)[0]["payload"]["fill_ratio"] == pytest.approx(0.0)


def test_manual_once_exercise_authorization_retry_and_scheduled_only(room) -> None:
    svc = _service()
    bank = "case:once_bank"
    buyer = "case:once_buyer"
    _seed_account(bank, _wan(22))
    _seed_account(buyer, 0.0)

    cid = _create_active(
        svc,
        title="manual once commitment, creator only",
        parties=[bank, buyer],
        rules=[_rule("r_exercise", condition=True, transfers=[_transfer(bank, buyer, _wan(18))])],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={
            "run_rules": {"actor_scope": "CREATOR_ONLY", "execution_mode": "MANUAL"}
        },
        creator=bank,
    )
    assert _cash(buyer) == pytest.approx(0.0)
    assert get_contract_record(cid).status == "ACTIVE"
    assert get_contract_record(cid).rule_state == {}
    assert _rule_events(cid) == []

    # Unauthorized signer cannot exercise; nothing is paid or recorded.
    with pytest.raises(ValueError, match="only contract creator can trigger"):
        svc.run_rules(contract_id=cid, actor_id=buyer)
    assert _cash(buyer) == pytest.approx(0.0)
    assert _cash(bank) == pytest.approx(_wan(22))
    assert _all_ledger_rows() == []
    assert _rule_events(cid) == []
    assert get_contract_record(cid).status == "ACTIVE"

    # Creator exercises once; retry cannot pay twice.
    svc.run_rules(contract_id=cid, actor_id=bank)
    ev_id = _event_id_for_rule(cid, "r_exercise")
    assert _cash(buyer) == pytest.approx(_wan(18))
    assert _cash(bank) == pytest.approx(_wan(4))
    _assert_ledger(
        ev_id,
        [(bank, "CASH", "CASH", -_wan(18)), (buyer, "CASH", "CASH", _wan(18))],
    )
    events_after_first = _events(cid)
    svc.run_rules(contract_id=cid, actor_id=bank)
    assert _cash(buyer) == pytest.approx(_wan(18))
    assert _cash(bank) == pytest.approx(_wan(4))
    assert _events(cid) == events_after_first
    assert get_contract_record(cid).rule_state["r_exercise"]["runs"] == 1
    assert get_contract_record(cid).status == "SETTLED"

    # Scheduled-only commitment: manual exercise is rejected, trusted system
    # trigger executes once.
    bank2 = "case:scheduled_bank"
    buyer2 = "case:scheduled_buyer"
    _seed_account(bank2, _wan(22))
    _seed_account(buyer2, 0.0)
    scheduled = _create_active(
        svc,
        title="scheduled-only disbursement",
        parties=[bank2, buyer2],
        rules=[_rule("r_exercise", condition=True, transfers=[_transfer(bank2, buyer2, _wan(18))])],
        default_policy=ALL_OR_NOTHING,
        trigger_policy={
            "run_rules": {"actor_scope": "SYSTEM_ONLY", "execution_mode": "SCHEDULED"}
        },
        creator=bank2,
    )
    with pytest.raises(ValueError, match="scheduled-only"):
        svc.run_rules(contract_id=scheduled, actor_id=bank2)
    assert _cash(buyer2) == pytest.approx(0.0)
    assert _cash(bank2) == pytest.approx(_wan(22))
    assert not [row for row in _all_ledger_rows() if row[0] in {bank2, buyer2}]
    with trusted_system_execution():
        svc.run_rules(contract_id=scheduled, actor_id="system:tick")
    assert _cash(buyer2) == pytest.approx(_wan(18))
    assert _cash(bank2) == pytest.approx(_wan(4))
    scheduled_ev = _event_id_for_rule(scheduled, "r_exercise")
    _assert_ledger(
        scheduled_ev,
        [(bank2, "CASH", "CASH", -_wan(18)), (buyer2, "CASH", "CASH", _wan(18))],
    )
    assert get_contract_record(scheduled).status == "SETTLED"


def test_manual_settle_contract_emits_settled_event_unlike_run_rules(room) -> None:
    svc = _service()
    x = "case:settle_x"
    y = "case:settle_y"
    _seed_account(x, _wan(100))
    _seed_account(y, 0.0)

    cid = _create_active(
        svc,
        title="manual settle_contract path",
        parties=[x, y],
        transfers=[_transfer(x, y, _wan(30))],
        default_policy=ALL_OR_NOTHING,
        creator=x,
    )
    assert get_contract_record(cid).has_rules is False
    assert _settled_events(cid) == []

    svc.settle_contract(contract_id=cid, actor_id=x)
    assert _cash(x) == pytest.approx(_wan(70))
    assert _cash(y) == pytest.approx(_wan(30))
    assert get_contract_record(cid).status == "SETTLED"
    settled = _settled_events(cid)
    assert len(settled) == 1
    settlement_event_id = settled[0]["payload"]["settlement_event_id"]
    assert settlement_event_id
    _assert_ledger(
        settlement_event_id,
        [(x, "CASH", "CASH", -_wan(30)), (y, "CASH", "CASH", _wan(30))],
    )
    events_after_first = _events(cid)
    ledger_after_first = _all_ledger_rows()

    # Retrying manual settlement is a silent no-op, not a second payment.
    svc.settle_contract(contract_id=cid, actor_id=x)
    assert _events(cid) == events_after_first
    assert _all_ledger_rows() == ledger_after_first
    assert _cash(x) == pytest.approx(_wan(70))
    assert _cash(y) == pytest.approx(_wan(30))


def test_insufficient_funds_defaults_atomically_and_retry_is_blocked(room) -> None:
    svc = _service()
    buyer = "case:ins_buyer"
    seller = "case:ins_seller"
    _seed_account(buyer, _wan(6))
    _seed_account(seller, 0.0)
    cid = _create_active(
        svc,
        title="all-or-nothing insufficient payment",
        parties=[buyer, seller],
        rules=[_rule("r_pay", transfers=[_transfer(buyer, seller, _wan(10))])],
        default_policy=ALL_OR_NOTHING,
        creator=buyer,
    )
    svc.run_rules(contract_id=cid, actor_id=buyer)
    record = get_contract_record(cid)
    assert record.status == "DEFAULTED"
    assert record.rule_state["r_pay"]["runs"] == 1
    rule_payload = _rule_events(cid)[0]["payload"]
    assert rule_payload["executed"] is True
    # An executed rule can carry a settlement_event_id with zero ledger rows.
    settlement_event_id = rule_payload["settlement_event_id"]
    assert settlement_event_id
    assert _ledger_for(settlement_event_id) == []
    assert _all_ledger_rows() == []
    assert _cash(buyer) == pytest.approx(_wan(6))
    assert _cash(seller) == pytest.approx(0.0)
    defaulted = _defaulted_events(cid)
    assert len(defaulted) == 1
    assert defaulted[0]["payload"]["fill_ratio"] == pytest.approx(0.0)
    assert defaulted[0]["payload"]["shortfall_by_from"] == {
        buyer: {"CASH:CASH": pytest.approx(_wan(10))}
    }
    assert _settled_events(cid) == []
    events_after_default = _events(cid)

    with pytest.raises(ValueError, match="contract defaulted"):
        svc.run_rules(contract_id=cid, actor_id=buyer)
    assert _events(cid) == events_after_default
    assert _all_ledger_rows() == []
    assert _cash(buyer) == pytest.approx(_wan(6))


def test_partial_fill_policy_scales_payment_and_still_defaults(room) -> None:
    svc = _service()
    buyer = "case:partial_buyer"
    seller = "case:partial_seller"
    _seed_account(buyer, _wan(6))
    _seed_account(seller, 0.0)
    # No default_policy => min_fill_ratio defaults to 0, so a 6/10 ratio fills.
    cid = _create_active(
        svc,
        title="proportional partial fill",
        parties=[buyer, seller],
        rules=[_rule("r_pay", transfers=[_transfer(buyer, seller, _wan(10))])],
        creator=buyer,
    )
    svc.run_rules(contract_id=cid, actor_id=buyer)
    event_id = _event_id_for_rule(cid, "r_pay")
    assert _cash(buyer) == pytest.approx(0.0)
    assert _cash(seller) == pytest.approx(_wan(6))
    _assert_ledger(
        event_id,
        [(buyer, "CASH", "CASH", -_wan(6)), (seller, "CASH", "CASH", _wan(6))],
    )
    record = get_contract_record(cid)
    assert record.status == "DEFAULTED"
    assert record.rule_state["r_pay"]["runs"] == 1
    defaulted = _defaulted_events(cid)
    assert len(defaulted) == 1
    assert defaulted[0]["payload"]["fill_ratio"] == pytest.approx(0.6)
    assert defaulted[0]["payload"]["shortfall_by_from"] == {
        buyer: {"CASH:CASH": pytest.approx(_wan(4))}
    }


def test_later_rule_default_keeps_earlier_payment_while_runtime_error_rolls_back(room) -> None:
    svc = _service()

    # Case A: r1 succeeds, r2 defaults.  The run commits r1's payment and the
    # contract becomes DEFAULTED; multi-rule chains are not all-or-nothing.
    a, b, c = "case:chain_a", "case:chain_b", "case:chain_c"
    _seed_account(a, _wan(10))
    _seed_account(b, 0.0)
    _seed_account(c, 0.0)
    cid = _create_active(
        svc,
        title="first rule paid then second rule defaults",
        parties=[a, b, c],
        rules=[
            _rule("r1", transfers=[_transfer(a, b, _wan(5))]),
            _rule("r2", transfers=[_transfer(c, b, _wan(5))]),
        ],
        default_policy=ALL_OR_NOTHING,
        creator=a,
    )
    svc.run_rules(contract_id=cid, actor_id=a)
    r1_ev = _event_id_for_rule(cid, "r1")
    assert _cash(a) == pytest.approx(_wan(5))
    assert _cash(b) == pytest.approx(_wan(5))
    assert _cash(c) == pytest.approx(0.0)
    _assert_ledger(
        r1_ev,
        [(a, "CASH", "CASH", -_wan(5)), (b, "CASH", "CASH", _wan(5))],
    )
    record = get_contract_record(cid)
    assert record.status == "DEFAULTED"
    assert record.rule_state["r1"]["runs"] == 1
    assert record.rule_state["r2"]["runs"] == 1
    defaulted = _defaulted_events(cid)
    assert len(defaulted) == 1
    assert defaulted[0]["payload"]["fill_ratio"] == pytest.approx(0.0)
    assert defaulted[0]["payload"]["shortfall_by_from"] == {
        c: {"CASH:CASH": pytest.approx(_wan(5))}
    }

    # Case B: r1 succeeds, then r2 hits a runtime evaluation error (unknown
    # account).  The whole run_rules transaction rolls back, including r1.
    a2, b2, c2 = "case:rollback_a", "case:rollback_b", "case:rollback_c"
    _seed_account(a2, _wan(10))
    _seed_account(b2, 0.0)
    _seed_account(c2, 0.0)
    cid2 = _create_active(
        svc,
        title="first rule paid then second rule runtime error",
        parties=[a2, b2, c2],
        rules=[
            _rule("r1", transfers=[_transfer(a2, b2, _wan(5))]),
            _rule(
                "r2",
                condition={"op": ">", "left": _var("cash:case:ghost_runtime"), "right": 0},
                transfers=[_transfer(c2, b2, _wan(1))],
            ),
        ],
        default_policy=ALL_OR_NOTHING,
        creator=a2,
    )
    with pytest.raises(ValueError, match="does not exist"):
        svc.run_rules(contract_id=cid2, actor_id=a2)
    assert _cash(a2) == pytest.approx(_wan(10))
    assert _cash(b2) == pytest.approx(0.0)
    assert not [row for row in _all_ledger_rows() if row[0] in {a2, b2, c2}]
    record2 = get_contract_record(cid2)
    assert record2.status == "ACTIVE"
    assert record2.rule_state == {}
    assert _rule_events(cid2) == []
    assert _defaulted_events(cid2) == []


# ===========================================================================
# 6. Promise vs commercial goal: condition not delivery, zero paid, short SETTLED
# ===========================================================================


def test_payment_condition_can_be_met_without_buyer_receiving_backup_capacity(room) -> None:
    svc = _service()

    # A) "Fee if the project has 80 万 cash" is not "fee if I get the slot".
    buyer = "case:nocap_buyer"
    seller = "case:nocap_seller"
    _seed_account(buyer, _wan(100))
    _seed_account(seller, 0.0)
    fee_id = _create_active(
        svc,
        title="capacity fee conditioned on buyer cash",
        parties=[buyer, seller],
        rules=[
            _rule(
                "r_fee",
                condition={"op": ">=", "left": _var(f"cash:{buyer}"), "right": _wan(80)},
                transfers=[_transfer(buyer, seller, _wan(2))],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=buyer,
    )
    svc.run_rules(contract_id=fee_id, actor_id=buyer)
    assert _cash(seller) == pytest.approx(_wan(2))
    assert _cash(buyer) == pytest.approx(_wan(98))
    assert get_contract_record(fee_id).status == "SETTLED"
    assert get_connection().execute("SELECT COUNT(*) AS n FROM rights").fetchone()["n"] == 0

    # B) "Fee if the delivery contract is SETTLED" where that contract only
    # moves a 1-credit confirmation and never touches any RIGHT.
    buyer2 = "case:nocap_buyer2"
    seller2 = "case:nocap_seller2"
    _seed_account(buyer2, _wan(100))
    _seed_account(seller2, 0.0)
    confirmation = _create_active(
        svc,
        title="delivery confirmation contract (cash only)",
        parties=[buyer2, seller2],
        rules=[
            _rule("r_confirm", transfers=[_transfer(buyer2, seller2, 1.0)])
        ],
        default_policy=ALL_OR_NOTHING,
        creator=buyer2,
    )
    fee_id2 = _create_active(
        svc,
        title="fee conditioned on confirmation contract status",
        parties=[buyer2, seller2],
        rules=[
            _rule(
                "r_fee",
                condition={
                    "op": "==",
                    "left": _var(f"contract.status:{confirmation}"),
                    "right": "SETTLED",
                },
                transfers=[_transfer(buyer2, seller2, _wan(2))],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=buyer2,
    )
    svc.run_rules(contract_id=confirmation, actor_id=buyer2)
    svc.run_rules(contract_id=fee_id2, actor_id=buyer2)
    assert get_contract_record(confirmation).status == "SETTLED"
    assert get_contract_record(fee_id2).status == "SETTLED"
    assert _cash(seller2) == pytest.approx(_wan(2) + 1.0)
    assert get_connection().execute("SELECT COUNT(*) AS n FROM rights").fetchone()["n"] == 0
    # Confirmed facts: fees paid and contracts SETTLED; no RIGHT was ever issued
    # or transferred, so the payment proves neither delivery nor usable capacity.
    # Best existing alternative: the atomic CASH+RIGHT rule tested above.
    assert _settled_events(confirmation) == []
    assert _settled_events(fee_id2) == []


def test_zero_payout_execution_is_settled_without_payment_event_or_ledger(room) -> None:
    svc = _service()
    alice = "case:zero_alice"
    bob = "case:zero_bob"
    _seed_account(alice, _wan(100))
    _seed_account(bob, _wan(100))
    cid = _create_active(
        svc,
        title="rule executes once but pays zero",
        parties=[alice, bob],
        rules=[_rule("r_zero", transfers=[_transfer(alice, bob, 0.0)])],
        default_policy=ALL_OR_NOTHING,
        creator=alice,
    )
    svc.run_rules(contract_id=cid, actor_id=alice)
    event_id = _event_id_for_rule(cid, "r_zero")
    rule_payload = _rule_events(cid)[0]["payload"]
    assert rule_payload["evaluated"] is True
    assert rule_payload["executed"] is True
    assert rule_payload["settlement_event_id"] == event_id
    assert _ledger_for(event_id) == []
    assert _all_ledger_rows() == []
    assert _cash(alice) == pytest.approx(_wan(100))
    assert _cash(bob) == pytest.approx(_wan(100))
    record = get_contract_record(cid)
    assert record.status == "SETTLED"
    assert record.rule_state["r_zero"]["runs"] == 1
    assert _defaulted_events(cid) == []
    assert _settled_events(cid) == []  # run_rules emits no contract.settled

    # Retry is silent and cannot add a payment or event.
    events_after = _events(cid)
    svc.run_rules(contract_id=cid, actor_id=alice)
    assert _events(cid) == events_after
    assert _cash(alice) == pytest.approx(_wan(100))
    assert _cash(bob) == pytest.approx(_wan(100))
    assert _all_ledger_rows() == []


# ===========================================================================
# 7. Gaps (report + strict xfail) and their best existing alternatives
# ===========================================================================


def _build_indistinguishable_shortfall_worlds(svc: ContractService) -> dict:
    """Build two real worlds with equal current state and different paid debt.

    World A: payer starts 16 万; debt pays 16 万 (partial); an unrelated
             alignment contract pays 3 万 to the lender -> lender 19 万.
    World B: payer starts 19 万; debt pays 19 万; unrelated alignment pays 0
             -> lender 19 万.
    Both worlds end with payer=0, lender=19 万, unrelated=0 before the guarantee;
    both debt contracts are DEFAULTED with runs=1; both alignment contracts are
    SETTLED with runs=1.  The only difference is how much the debt actually paid
    (16 万 vs 19 万), which is visible in ledger rows and the DEFAULTED payload
    (fill 0.8 vs 0.95, shortfall 4 万 vs 1 万), but not via any DSL variable.
    """

    worlds: dict[str, dict] = {}
    for tag, payer_wan, unrelated_wan in (("a", 16, 3), ("b", 19, 0)):
        payer = f"gap:{tag}:payer"
        lender = f"gap:{tag}:lender"
        unrelated = f"gap:{tag}:unrelated"
        guarantor = f"gap:{tag}:guarantor"
        _seed_account(payer, _wan(payer_wan))
        _seed_account(lender, 0.0)
        _seed_account(unrelated, _wan(unrelated_wan))
        _seed_account(guarantor, _wan(10))

        debt_id = _create_active(
            svc,
            title=f"pre-existing debt 20 万 ({tag})",
            parties=[payer, lender],
            rules=[_rule("r_debt", transfers=[_transfer(payer, lender, _wan(20))])],
            default_policy=None,
            creator=lender,
        )
        svc.run_rules(contract_id=debt_id, actor_id=lender)
        debt_event_id = _event_id_for_rule(debt_id, "r_debt")
        paid = sum(row[3] for row in _ledger_for(debt_event_id) if row[0] == lender)
        debt_record = get_contract_record(debt_id)
        debt_defaulted = _defaulted_events(debt_id)
        assert len(debt_defaulted) == 1

        # Unrelated alignment flow: A moves 3 万, B moves 0; both contracts
        # execute once and settle with the same status/runs.
        align_id = _create_active(
            svc,
            title=f"unrelated alignment inflow ({tag})",
            parties=[unrelated, lender],
            rules=[
                _rule(
                    "r_align",
                    transfers=[
                        _transfer(
                            unrelated,
                            lender,
                            _expr("min", _wan(3), _var(f"cash:{unrelated}")),
                        )
                    ],
                )
            ],
            default_policy=None,
            creator=unrelated,
        )
        svc.run_rules(contract_id=align_id, actor_id=unrelated)
        align_record = get_contract_record(align_id)
        assert align_record.status == "SETTLED"

        visible_before_topup = {
            "cash_payer": _cash(payer),
            "cash_lender": _cash(lender),
            "cash_unrelated": _cash(unrelated),
            "pos_payer": _positions(payer),
            "pos_lender": _positions(lender),
            "price": resolve_var("price:COLLATERAL"),
            "debt_status": debt_record.status,
            "debt_runs": debt_record.rule_state["r_debt"]["runs"],
            "align_status": align_record.status,
            "align_runs": align_record.rule_state["r_align"]["runs"],
            "payer_status": get_snapshot(payer).status,
            "lender_status": get_snapshot(lender).status,
            "unrelated_status": get_snapshot(unrelated).status,
        }

        # Best available existing-variable proxy for "top up the shortfall":
        # read the lender's current cash.  Both worlds have lender=19 万, so it
        # pays 1 万 in both.
        topup_quantity = _expr(
            "min",
            _wan(4),
            _op("max", 0, _op("sub", _wan(20), _var(f"cash:{lender}"))),
        )
        topup_id = _create_active(
            svc,
            title=f"post-hoc shortfall top-up ({tag})",
            parties=[guarantor, lender],
            rules=[_rule("r_topup", transfers=[_transfer(guarantor, lender, topup_quantity)])],
            default_policy=None,
            creator=guarantor,
        )
        svc.run_rules(contract_id=topup_id, actor_id=guarantor)
        topup_event_id = _event_id_for_rule(topup_id, "r_topup")
        topup_payout = sum(row[3] for row in _ledger_for(topup_event_id) if row[0] == lender)

        worlds[tag] = {
            "debt_id": debt_id,
            "align_id": align_id,
            "topup_id": topup_id,
            "debt_event_id": debt_event_id,
            "paid": paid,
            "visible": visible_before_topup,
            "debt_fill_ratio": debt_defaulted[0]["payload"]["fill_ratio"],
            "debt_shortfall": debt_defaulted[0]["payload"]["shortfall_by_from"],
            "topup_payout": topup_payout,
            "desired_topup": _wan(20) - paid,
            "payer": payer,
            "lender": lender,
            "unrelated": unrelated,
            "guarantor": guarantor,
        }
    return worlds


def test_gap_indistinguishable_worlds_have_identical_visible_state_but_different_paid(
    room,
) -> None:
    svc = _service()
    worlds = _build_indistinguishable_shortfall_worlds(svc)
    a, b = worlds["a"], worlds["b"]

    # Confirmed facts differ: 16 万 vs 19 万 actually paid by the original debt.
    assert a["paid"] == pytest.approx(_wan(16))
    assert b["paid"] == pytest.approx(_wan(19))
    assert a["debt_fill_ratio"] == pytest.approx(0.8)
    assert b["debt_fill_ratio"] == pytest.approx(0.95)
    assert a["debt_shortfall"] == {a["payer"]: {"CASH:CASH": pytest.approx(_wan(4))}}
    assert b["debt_shortfall"] == {b["payer"]: {"CASH:CASH": pytest.approx(_wan(1))}}

    # Every existing condition variable / current-state read used above is
    # identical in the two worlds when the guarantee is written.
    for key in (
        "cash_payer",
        "cash_lender",
        "cash_unrelated",
        "pos_payer",
        "pos_lender",
        "price",
        "debt_status",
        "debt_runs",
        "align_status",
        "align_runs",
        "payer_status",
        "lender_status",
        "unrelated_status",
    ):
        assert a["visible"][key] == b["visible"][key], key
    assert a["visible"]["cash_payer"] == pytest.approx(0.0)
    assert a["visible"]["cash_lender"] == pytest.approx(_wan(19))
    assert a["visible"]["cash_unrelated"] == pytest.approx(0.0)
    assert a["visible"]["debt_status"] == "DEFAULTED"
    assert a["visible"]["debt_runs"] == 1
    assert a["visible"]["align_status"] == "SETTLED"
    assert a["visible"]["align_runs"] == 1
    assert a["visible"]["price"] == pytest.approx(10_000.0)

    # The best existing-variable proxy pays the same 1 万 in both worlds, while
    # the required top-up is 4 万 in A and 1 万 in B.
    assert a["topup_payout"] == pytest.approx(_wan(1))
    assert b["topup_payout"] == pytest.approx(_wan(1))
    assert a["desired_topup"] == pytest.approx(_wan(4))
    assert b["desired_topup"] == pytest.approx(_wan(1))
    assert a["topup_payout"] != pytest.approx(a["desired_topup"])
    assert b["topup_payout"] == pytest.approx(b["desired_topup"])


@pytest.mark.xfail(
    strict=True,
    reason=(
        "G1: DSL can read cash/pos/price/contract.status/contract.runs but not the "
        "actual paid amount of an obligation; identical visible states need 4万 vs 1万"
    ),
)
def test_gap_posthoc_shortfall_topup_cannot_be_derived_from_existing_vars(room) -> None:
    svc = _service()
    worlds = _build_indistinguishable_shortfall_worlds(svc)
    a, b = worlds["a"], worlds["b"]
    # Desired: one unchanged rule pays the real shortfall of the pre-existing
    # debt: 20 万 - 16 万 = 4 万 in A, 20 万 - 19 万 = 1 万 in B.
    # Actual with the best existing proxy: 1 万 in both worlds (see companion).
    assert a["topup_payout"] == pytest.approx(a["desired_topup"])
    assert b["topup_payout"] == pytest.approx(b["desired_topup"])


@pytest.mark.xfail(
    strict=True,
    reason=(
        "G2: once/interval schedules have no deadline/ends_at and no time variable; "
        "a pure-cash commitment still executes after its agreed exercise deadline"
    ),
)
def test_gap_manual_once_has_no_deadline_or_time_gate(room, monkeypatch) -> None:
    svc = _service()
    bank = "gap:deadline_bank"
    buyer = "gap:deadline_buyer"
    _seed_account(bank, _wan(22))
    _seed_account(buyer, 0.0)

    # Commitment: buyer may exercise once by 16:00; after that it should lapse.
    # A prose memo is not engine-readable and no deadline/ends_at field exists;
    # only once/interval (not-before, max_runs) schedule controls are recognized.
    cid = _create_active(
        svc,
        title="financing commitment exercisable until 16:00",
        parties=[bank, buyer],
        rules=[_rule("r_exercise", condition=True, transfers=[_transfer(bank, buyer, _wan(18))])],
        default_policy=ALL_OR_NOTHING,
        creator=bank,
    )

    after_deadline = FIXED_NOW + timedelta(hours=1, minutes=1)  # 16:01
    assert should_run({"type": "once"}, {}, now=after_deadline) is True
    _set_now(monkeypatch, after_deadline)
    svc.run_rules(contract_id=cid, actor_id=buyer)

    # Desired: no payment after the deadline.  Actual: the rule executes anyway
    # because neither the schedule nor condition can read a deadline/time.
    assert _all_ledger_rows() == []
    assert _cash(buyer) == pytest.approx(0.0)
    assert get_contract_record(cid).status == "ACTIVE"


def test_locked_right_cannot_be_transferred_by_contract(room) -> None:
    svc = _service()
    buyer = "gap:lock_buyer"
    seller = "gap:lock_seller"
    issuer = "gap:lock_issuer"
    _seed_account(buyer, _wan(100))
    _seed_account(seller, 0.0)
    _seed_account(issuer, _wan(100))
    cred = _new_credential_id("gap_lock")
    _issue_slot(cred, holder=seller, issuer=issuer)
    lock_credential(
        credential_id=cred,
        holder_id=seller,
        locked_by=buyer,
        expected_version=1,
        event_id=f"lock-{uuid4().hex}",
        now=FIXED_NOW,
    )
    cid = _create_active(
        svc,
        title="cash-right swap while the right is locked",
        parties=[buyer, seller],
        rules=[
            _rule(
                "r_swap",
                transfers=[
                    _transfer(buyer, seller, _wan(50)),
                    _transfer(seller, buyer, 1.0, asset_type="RIGHT", symbol=cred),
                ],
            )
        ],
        default_policy=ALL_OR_NOTHING,
        creator=buyer,
    )
    svc.run_rules(contract_id=cid, actor_id=buyer)

    # A lock is an effective transfer restriction: no cash moves and the right
    # stays with the holder.
    assert _all_ledger_rows() == []
    assert get_right_row(cred)["holder_id"] == seller
    assert get_right_row(cred)["status"] == "LOCKED"
    assert get_contract_record(cid).status == "DEFAULTED"
