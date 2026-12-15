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

from ifrontier.infra.sqlite import db as db_module
from ifrontier.infra.sqlite.companies import current_company, record_state
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import (
    apply_trade_executed,
    create_account,
    get_snapshot,
)
from ifrontier.infra.sqlite.market import record_trade
from ifrontier.infra.sqlite.orders import list_open_orders_by_account
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.infra.sqlite.securities import (
    assert_symbol_tradable,
    get_security,
    set_status,
    upsert_security,
)
from ifrontier.services.account_report import (
    RESERVATION_MODEL_AVAILABLE,
    build_account_report,
)
from ifrontier.services.contracts import ContractService
from ifrontier.services.matching import submit_limit_order
from ifrontier.services.valuation import value_snapshot
from ifrontier.services.victory import (
    BANKRUPTCY_REVIVAL_THRESHOLD,
    BANKRUPTCY_THRESHOLD,
    VictoryService,
)

_STATE_TABLES = (
    "accounts",
    "positions",
    "ledger_entries",
    "market_trades",
    "orders",
    "contracts",
    "proposals",
    "events",
    "securities",
    "company_history",
)


@pytest.fixture
def isolated_room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    rooms_dir = tmp_path / "rooms"

    def _db_path(room_id: str) -> Path:
        room_dir = rooms_dir / room_id
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    monkeypatch.setattr(db_module, "_get_db_path", _db_path)
    room_id = f"b1_report_{uuid4().hex[:10]}"
    token = room_id_var.set(room_id)
    init_schema()
    try:
        yield room_id
    finally:
        room_id_var.reset(token)
        close_connection(room_id)


def _set_account(
    account_id: str,
    *,
    cash: float | None = None,
    status: str | None = None,
    total_valuation: float | None = None,
) -> None:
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
        if total_valuation is not None:
            conn.execute(
                "UPDATE accounts SET total_valuation = ? WHERE account_id = ?",
                (float(total_valuation), account_id.lower()),
            )


def _seed_position(account_id: str, symbol: str, quantity: float) -> None:
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?) "
            "ON CONFLICT(account_id, symbol) DO UPDATE SET quantity = excluded.quantity",
            (account_id.lower(), symbol, float(quantity)),
        )


def _state_fingerprint(account_id: str) -> dict:
    conn = get_connection()
    counts = {}
    for table in _STATE_TABLES:
        row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        counts[table] = int(row[0] or 0)
    row = conn.execute(
        "SELECT cash, status, total_valuation FROM accounts WHERE account_id = ?",
        (account_id.lower(),),
    ).fetchone()
    return {
        "total_changes": int(conn.total_changes),
        "counts": counts,
        "account": dict(row) if row is not None else None,
    }


def _position(report: dict, symbol: str) -> dict:
    for item in report["positions"]:
        if item["symbol"] == symbol:
            return item
    raise AssertionError(f"position {symbol} missing from report")


def _warning_codes(report: dict) -> set[str]:
    return {str(w["code"]) for w in report["warnings"]}


def _json_safe(report: dict) -> str:
    return json.dumps(report, ensure_ascii=False, allow_nan=False)


def _active_contract(
    service: ContractService,
    *,
    title: str,
    transfers: list[dict],
    parties: list[str],
    signers: list[str],
    actor_id: str,
) -> str:
    contract_id = service.create_contract(
        kind="CUSTOM",
        title=title,
        terms={"transfers": transfers},
        parties=parties,
        required_signers=signers,
        actor_id=actor_id,
    )
    for signer in signers:
        service.sign_contract(contract_id=contract_id, signer=signer)
    service.activate_contract(contract_id=contract_id, actor_id=actor_id)
    return contract_id


# ---------------------------------------------------------------------------
# B1 acceptance counterexamples
# ---------------------------------------------------------------------------


def test_borrow_950k_repay_960k_conserves_cash_and_keeps_principal_out_of_profit(
    isolated_room: str,
) -> None:
    borrower = "user:borrower"
    lender = "user:lender"
    create_account(borrower, "user", initial_cash=50_000.0)
    create_account(lender, "user", initial_cash=1_000_000.0)
    total_before = get_snapshot(borrower).cash + get_snapshot(lender).cash
    assert total_before == pytest.approx(1_050_000.0)

    service = ContractService(SqliteEventStore())
    loan_id = _active_contract(
        service,
        title="loan principal 950k",
        transfers=[
            {
                "from": lender,
                "to": borrower,
                "asset_type": "CASH",
                "symbol": "CASH",
                "quantity": 950_000.0,
            }
        ],
        parties=[borrower, lender],
        signers=[lender],
        actor_id=lender,
    )
    assert "MISSING" not in loan_id

    # Before disbursement: cash has not moved, but an active contract exists.
    before_borrow = build_account_report(borrower, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert before_borrow["cash"]["balance"] == pytest.approx(50_000.0)
    assert before_borrow["cash"]["available"]["amount"] == pytest.approx(50_000.0)
    inventory = before_borrow["obligations"]["contract_inventory"]
    assert inventory["involving_account"] == 1
    assert inventory["active_involving_account"] == 1
    assert before_borrow["obligations"]["payables"] is None
    assert before_borrow["obligations"]["status"] == "unknown"

    # Disburse principal: cash rises by 950k while the obligation is still not
    # a structured liability record.
    service.settle_contract(contract_id=loan_id, actor_id=lender)
    borrowed = build_account_report(borrower, now=datetime(2026, 1, 2, tzinfo=timezone.utc))
    assert borrowed["cash"]["balance"] == pytest.approx(1_000_000.0)
    assert borrowed["cash"]["available"]["amount"] == pytest.approx(1_000_000.0)
    assert borrowed["cash"]["available"]["reserved"] is None
    assert borrowed["cash"]["available"]["modeled"] is False
    assert borrowed["cash"]["available"]["lock_model"]["detected_schema_markers"] == []
    assert borrowed["reconciliation"]["cash"]["ledger_cash_delta_sum"] == pytest.approx(950_000.0)
    assert borrowed["reconciliation"]["cash"]["unrecorded_cash"] == pytest.approx(50_000.0)
    assert borrowed["cash"]["classification"]["borrowed_principal_is_real_cash"] is True
    assert borrowed["cash"]["classification"]["borrowed_principal_is_profit"] is False
    assert borrowed["cash"]["classification"]["income_statement_modeled"] is False
    assert borrowed["cash"]["classification"]["profit_status"] == "unmodeled"
    assert borrowed["net_worth"]["status"] == "unknown"
    assert borrowed["net_worth"]["amount"] is None
    assert borrowed["obligations"]["payables"] is None
    assert _warning_codes(borrowed).isdisjoint({"missing_price:x"})
    _json_safe(borrowed)

    # Repay 960k: borrower loses 10k of total cash relative to before borrowing.
    repay_id = _active_contract(
        service,
        title="repay 960k",
        transfers=[
            {
                "from": borrower,
                "to": lender,
                "asset_type": "CASH",
                "symbol": "CASH",
                "quantity": 960_000.0,
            }
        ],
        parties=[borrower, lender],
        signers=[borrower],
        actor_id=borrower,
    )
    service.settle_contract(contract_id=repay_id, actor_id=borrower)

    borrower_report = build_account_report(
        borrower, now=datetime(2026, 1, 3, tzinfo=timezone.utc)
    )
    lender_report = build_account_report(
        lender, now=datetime(2026, 1, 3, tzinfo=timezone.utc)
    )
    assert borrower_report["cash"]["balance"] == pytest.approx(40_000.0)
    assert borrower_report["cash"]["balance"] - 50_000.0 == pytest.approx(-10_000.0)
    assert borrower_report["reconciliation"]["cash"]["ledger_cash_delta_sum"] == pytest.approx(-10_000.0)
    assert borrower_report["reconciliation"]["cash"]["unrecorded_cash"] == pytest.approx(50_000.0)
    assert borrower_report["reconciliation"]["ledger_entry_count"] == 2
    assert lender_report["cash"]["balance"] == pytest.approx(1_010_000.0)
    assert lender_report["reconciliation"]["cash"]["ledger_cash_delta_sum"] == pytest.approx(10_000.0)
    assert lender_report["reconciliation"]["cash"]["unrecorded_cash"] == pytest.approx(1_000_000.0)
    assert (
        borrower_report["cash"]["balance"] + lender_report["cash"]["balance"]
        == pytest.approx(total_before)
    )
    assert (
        borrower_report["reconciliation"]["cash"]["ledger_cash_delta_sum"]
        + lender_report["reconciliation"]["cash"]["ledger_cash_delta_sum"]
        == pytest.approx(0.0)
    )

    # Contract counts remain only an inventory; no structured debt is invented.
    assert borrower_report["obligations"]["contract_inventory"]["involving_account"] == 2
    assert borrower_report["obligations"]["contract_inventory"]["active_involving_account"] == 0
    assert borrower_report["obligations"]["payables"] is None
    assert borrower_report["guarantees"]["max_loss"] is None
    assert borrower_report["net_worth"]["amount"] is None

    before_report = _state_fingerprint(borrower)
    again = build_account_report(borrower, now=datetime(2026, 1, 4, tzinfo=timezone.utc))
    assert _state_fingerprint(borrower) == before_report
    assert again["cash"]["balance"] == pytest.approx(40_000.0)
    _json_safe(again)


def test_cash_100_with_70_and_40_quotes_has_no_reservation_and_flags_overcommit(
    isolated_room: str,
) -> None:
    account = "user:reserver"
    create_account(account, "user", initial_cash=100.0)
    upsert_security(symbol="B1QUOTE", sector="TEST", status="TRADABLE", seed_price=40.0)

    # 70 and 40 are just open BUY intentions.  The current matching engine does
    # not check, freeze or reserve cash when an order is inserted.
    order_70, matches_70 = submit_limit_order(
        account_id=account, symbol="B1QUOTE", side="BUY", price=70.0, quantity=1.0
    )
    order_40, matches_40 = submit_limit_order(
        account_id=account, symbol="B1QUOTE", side="BUY", price=40.0, quantity=1.0
    )
    assert matches_70 == [] and matches_40 == []
    assert RESERVATION_MODEL_AVAILABLE is False

    report = build_account_report(account, now=datetime(2026, 2, 1, tzinfo=timezone.utc))
    available = report["cash"]["available"]
    assert report["cash"]["balance"] == pytest.approx(100.0)
    assert available["amount"] == pytest.approx(100.0)
    assert available["deducted"] == pytest.approx(0.0)
    # Unknown/unmodeled is null, not a fabricated 70 or 0 reservation.
    assert available["reserved"] is None
    assert available["modeled"] is False
    assert available["status"] == "no_reservation_model"
    assert available["lock_model"]["modeled"] is False
    assert available["lock_model"]["detected_schema_markers"] == []

    open_orders = report["open_orders"]
    assert open_orders["modeled_as_locks"] is False
    assert open_orders["count"] == 2
    assert open_orders["buy_notional_total"] == pytest.approx(110.0)
    assert open_orders["cash_exposure_exceeds_available_cash"] is True
    items = {item["order_id"]: item for item in open_orders["items"]}
    assert items[order_70]["notional"] == pytest.approx(70.0)
    assert items[order_40]["notional"] == pytest.approx(40.0)
    for item in items.values():
        assert item["reserved_cash"] is None
        assert item["reserved_quantity"] is None
    assert "open_orders_no_lock" in _warning_codes(report)
    assert "order_notional_exceeds_cash" in _warning_codes(report)

    # No cash moved and both orders are still open.
    assert get_snapshot(account).cash == pytest.approx(100.0)
    assert {o.order_id for o in list_open_orders_by_account(account)} == {
        order_70,
        order_40,
    }
    _json_safe(report)


def test_positions_distinguish_missing_zero_and_genesis_quotes(
    isolated_room: str,
) -> None:
    account = "user:marks"
    create_account(account, "user", initial_cash=1_000.0)
    _seed_position(account, "GENESIS_ONLY", 10.0)
    _seed_position(account, "ZERO_QUOTED", 5.0)
    _seed_position(account, "NO_QUOTE", 2.0)
    quote_time = datetime(2026, 1, 2, tzinfo=timezone.utc)

    # Genesis marker: quantity=0, positive seed price.  It can price a
    # reference value but is not real traded volume or recovery evidence.
    record_trade(
        symbol="GENESIS_ONLY",
        price=50.0,
        quantity=0.0,
        occurred_at=quote_time,
        event_id="genesis:unit-test",
    )
    # record_trade() itself rejects non-positive prices; insert a legacy/corrupt
    # zero quote directly into the real market_trades table.
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT INTO market_trades(symbol, price, quantity, occurred_at, event_id) "
            "VALUES (?, ?, ?, ?, ?)",
            ("ZERO_QUOTED", 0.0, 1.0, quote_time.isoformat(), "zero-price-legacy"),
        )

    report = build_account_report(
        account, now=datetime(2026, 1, 3, tzinfo=timezone.utc)
    )
    genesis = _position(report, "GENESIS_ONLY")
    zero = _position(report, "ZERO_QUOTED")
    missing = _position(report, "NO_QUOTE")

    assert genesis["quote"]["status"] == "available"
    assert genesis["quote"]["price"] == pytest.approx(50.0)
    assert genesis["quote"]["occurred_at"] == quote_time.isoformat()
    assert genesis["reference_value"] == pytest.approx(500.0)
    assert genesis["quote"]["is_genesis_marker"] is True
    assert genesis["quote"]["is_real_trade"] is False
    assert genesis["quote"]["market_activity"] == {
        "real_trade_count": 0,
        "traded_quantity_total": 0.0,
        "has_real_trade": False,
    }
    assert "genesis_quote:GENESIS_ONLY" in _warning_codes(report)

    assert zero["quote"]["status"] == "zero"
    assert zero["quote"]["price"] == pytest.approx(0.0)
    assert zero["reference_value"] == pytest.approx(0.0)
    assert "ZERO_QUOTED" not in report["asset_side"]["missing_prices"]
    assert report["asset_side"]["zero_priced_symbols"] == ["ZERO_QUOTED"]
    assert "zero_price:ZERO_QUOTED" in _warning_codes(report)

    assert missing["quote"]["status"] == "missing"
    assert missing["quote"]["price"] is None
    assert missing["reference_value"] is None
    assert report["asset_side"]["missing_prices"] == ["NO_QUOTE"]
    assert report["asset_side"]["complete"] is False
    assert report["asset_side"]["positions_reference_value"] == pytest.approx(500.0)
    assert report["asset_side"]["partial_total_reference_value"] == pytest.approx(1_500.0)
    assert report["asset_side"]["total_reference_value"] is None

    # Same numbers as the shared valuator: genesis is priced, zero differs from
    # missing, and missing symbols prevent a complete total.
    shared = value_snapshot(get_snapshot(account))
    assert shared.missing_prices == ["NO_QUOTE"]
    assert shared.prices["GENESIS_ONLY"] == pytest.approx(50.0)
    assert shared.prices["ZERO_QUOTED"] == pytest.approx(0.0)
    assert shared.equity_value == pytest.approx(report["asset_side"]["positions_discounted_value"])
    assert shared.total_value == pytest.approx(
        report["asset_side"]["partial_total_reference_value"]
    )

    assert report["net_worth"]["status"] == "unknown"
    assert report["net_worth"]["amount"] is None
    assert "missing_price:NO_QUOTE" in report["missing_items"]
    reference = report["bankruptcy_screen"]["existing_rule_reference"]
    assert report["bankruptcy_screen"]["status"] == "indeterminate"
    assert reference["evaluable"] is False
    assert reference["would_refuse"] is True
    assert reference["refusal_reason"] == "missing_prices"
    assert reference["would_bankrupt"] is None
    assert reference["would_status"] is None
    assert "missing_prices" in report["bankruptcy_screen"]["reasons"]
    _json_safe(report)


def test_tiny_trade_reprices_entire_position_and_marks_thin_quote(
    isolated_room: str,
) -> None:
    account = "user:thin"
    create_account(account, "user", initial_cash=1_000.0)
    _seed_position(account, "THIN", 100.0)
    t0 = datetime(2026, 2, 10, tzinfo=timezone.utc)
    record_trade(symbol="THIN", price=100.0, quantity=1.0, occurred_at=t0, event_id="thin-1")

    first = build_account_report(account, now=t0)
    first_pos = _position(first, "THIN")
    assert first_pos["quote"]["quantity"] == pytest.approx(1.0)
    assert first_pos["reference_value"] == pytest.approx(10_000.0)
    assert first_pos["thin_last_trade"] is True
    assert "thin_quote:THIN" in _warning_codes(first)

    # A tiny 0.0001-unit print changes the valuation of all 100 units.
    t1 = t0 + timedelta(minutes=1)
    record_trade(
        symbol="THIN",
        price=1_000.0,
        quantity=0.0001,
        occurred_at=t1,
        event_id="thin-2",
    )
    second = build_account_report(account, now=t1)
    second_pos = _position(second, "THIN")
    assert second_pos["quote"]["price"] == pytest.approx(1_000.0)
    assert second_pos["quote"]["quantity"] == pytest.approx(0.0001)
    assert second_pos["reference_value"] == pytest.approx(100_000.0)
    assert second_pos["thin_last_trade"] is True
    assert second["asset_side"]["total_reference_value"] == pytest.approx(101_000.0)
    shared = value_snapshot(get_snapshot(account))
    assert shared.total_value == pytest.approx(101_000.0)
    assert "thin_quote:THIN" in _warning_codes(second)


def test_halted_and_exited_securities_keep_historical_quotes(
    isolated_room: str,
) -> None:
    account = "user:history"
    create_account(account, "user", initial_cash=0.0)
    t0 = datetime(2026, 3, 1, tzinfo=timezone.utc)
    upsert_security(symbol="B1HALT", sector="TEST", status="TRADABLE", seed_price=10.0)
    upsert_security(symbol="B1EXIT", sector="TEST", status="TRADABLE", seed_price=10.0)
    record_trade(symbol="B1HALT", price=20.0, quantity=5.0, occurred_at=t0, event_id="halt-trade")
    record_trade(symbol="B1EXIT", price=30.0, quantity=5.0, occurred_at=t0, event_id="exit-trade")
    _seed_position(account, "B1HALT", 3.0)
    _seed_position(account, "B1EXIT", 4.0)

    set_status(symbol="B1HALT", status="HALTED")
    record_state(
        symbol="B1EXIT",
        state="EXITED",
        event_id="exit-event-1",
        reason="unit-test issuer exit",
        now=t0 + timedelta(hours=1),
    )
    assert get_security("B1HALT").status == "HALTED"
    assert get_security("B1EXIT").status == "HALTED"
    assert current_company("B1EXIT")["state"] == "EXITED"

    report = build_account_report(account, now=t0 + timedelta(hours=2))
    halted = _position(report, "B1HALT")
    exited = _position(report, "B1EXIT")
    assert halted["quote"]["price"] == pytest.approx(20.0)
    assert halted["reference_value"] == pytest.approx(60.0)
    assert halted["security"]["status"] == "HALTED"
    assert halted["security"]["tradable"] is False
    assert exited["quote"]["price"] == pytest.approx(30.0)
    assert exited["reference_value"] == pytest.approx(120.0)
    assert exited["security"]["status"] == "HALTED"
    assert exited["security"]["tradable"] is False
    assert exited["security"]["company_state"] == "EXITED"
    assert report["asset_side"]["complete"] is True
    assert report["asset_side"]["total_reference_value"] == pytest.approx(180.0)
    assert "security_halted:B1HALT" in _warning_codes(report)
    assert "company_exited:B1EXIT" in _warning_codes(report)

    # New orders still refuse; the report uses the historical last prints.
    with pytest.raises(ValueError, match="symbol halted"):
        assert_symbol_tradable("B1HALT")
    with pytest.raises(ValueError, match="symbol halted"):
        assert_symbol_tradable("B1EXIT")


def test_missing_price_report_is_read_only_and_refuses_bankruptcy_inference(
    isolated_room: str,
) -> None:
    account = "user:missing"
    create_account(account, "user", initial_cash=0.0)
    _seed_position(account, "MISSING_PX", 1.0)
    _set_account(account, status="ACTIVE", total_valuation=2720.0)
    before = _state_fingerprint(account)

    report = build_account_report(
        account, now=datetime(2026, 4, 1, tzinfo=timezone.utc)
    )
    assert _state_fingerprint(account) == before
    assert report["current_status"] == "ACTIVE"
    assert report["stored_total_valuation"] == pytest.approx(2720.0)
    assert report["net_worth"]["status"] == "unknown"
    assert report["net_worth"]["amount"] is None
    assert report["bankruptcy_screen"]["status"] == "indeterminate"
    assert report["bankruptcy_screen"]["threshold"] == 2720.0
    assert report["bankruptcy_screen"]["revival_threshold"] == 3000.0
    reference = report["bankruptcy_screen"]["existing_rule_reference"]
    assert reference["evaluable"] is False
    assert reference["would_refuse"] is True
    assert reference["would_bankrupt"] is None
    assert reference["would_status"] is None
    assert "asset_side_incomplete" in _warning_codes(report)
    _json_safe(report)

    # The existing settlement path refuses missing prices before writing.
    with pytest.raises(ValueError, match="Missing valuation price for MISSING_PX"):
        VictoryService().update_player_settlement(account)
    assert _state_fingerprint(account) == before


@pytest.mark.parametrize(
    ("cash", "initial_status", "expected"),
    [
        (0.0, "ACTIVE", "BANKRUPT"),
        (2720.0, "ACTIVE", "BANKRUPT"),
        (2720.01, "ACTIVE", "ACTIVE"),
        (2999.99, "BANKRUPT", "BANKRUPT"),
        (3000.0, "BANKRUPT", "ACTIVE"),
        (0.0, "SPECTATOR", "SPECTATOR"),
        (100.0, "RETIRED", "BANKRUPT"),
    ],
)
def test_existing_rule_reference_matches_victory_and_report_never_writes(
    isolated_room: str,
    cash: float,
    initial_status: str,
    expected: str,
) -> None:
    account = f"user:settle_{uuid4().hex[:6]}"
    create_account(account, "user", initial_cash=cash)
    _set_account(account, status=initial_status, total_valuation=9876.54)
    before = _state_fingerprint(account)

    report = build_account_report(
        account, now=datetime(2026, 4, 2, tzinfo=timezone.utc)
    )
    assert _state_fingerprint(account) == before
    assert report["current_status"] == initial_status
    assert report["stored_total_valuation"] == pytest.approx(9876.54)
    assert report["net_worth"]["status"] == "unknown"
    assert report["net_worth"]["amount"] is None
    assert report["bankruptcy_screen"]["status"] == "indeterminate"
    assert report["bankruptcy_screen"]["threshold"] == 2720.0
    assert report["bankruptcy_screen"]["revival_threshold"] == 3000.0
    reference = report["bankruptcy_screen"]["existing_rule_reference"]
    assert reference["evaluable"] is True
    assert reference["would_refuse"] is False
    assert reference["would_status"] == expected
    assert reference["would_bankrupt"] is (expected == "BANKRUPT")
    assert reference["would_change_status"] is (expected != initial_status)

    # The existing settlement rule still produces exactly this result and is
    # the only call in this test that writes.
    result = VictoryService().update_player_settlement(account)
    assert result["status"] == expected
    assert get_snapshot(account).status == expected
    assert BANKRUPTCY_THRESHOLD == 2720.0
    assert BANKRUPTCY_REVIVAL_THRESHOLD == 3000.0


def test_cash_and_equity_reconcile_to_ledger_with_unrecorded_opening(
    isolated_room: str,
) -> None:
    buyer = "user:buyer"
    seller = "user:seller"
    create_account(buyer, "user", initial_cash=1_000.0)
    create_account(seller, "user", initial_cash=0.0)
    upsert_security(symbol="B1LEDGER", sector="TEST", status="TRADABLE", seed_price=150.0)
    record_trade(
        symbol="B1LEDGER",
        price=150.0,
        quantity=10.0,
        occurred_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
        event_id="quote-event-1",
    )
    _seed_position(seller, "B1LEDGER", 10.0)  # opening position, not in ledger
    apply_trade_executed(
        buy_account_id=buyer,
        sell_account_id=seller,
        symbol="B1LEDGER",
        price=150.0,
        quantity=4.0,
        event_id="trade-event-1",
    )

    buyer_report = build_account_report(
        buyer, now=datetime(2026, 5, 2, tzinfo=timezone.utc)
    )
    seller_report = build_account_report(
        seller, now=datetime(2026, 5, 2, tzinfo=timezone.utc)
    )
    assert buyer_report["cash"]["balance"] == pytest.approx(400.0)
    buyer_cash = buyer_report["reconciliation"]["cash"]
    assert buyer_cash["ledger_cash_delta_sum"] == pytest.approx(-600.0)
    assert buyer_cash["unrecorded_cash"] == pytest.approx(1_000.0)
    assert buyer_cash["reconciled"] is False
    assert buyer_cash["status"] == "unrecorded_opening_or_direct_adjustment"
    buyer_equity = {
        row["symbol"]: row for row in buyer_report["reconciliation"]["equity"]
    }
    assert buyer_equity["B1LEDGER"]["position_quantity"] == pytest.approx(4.0)
    assert buyer_equity["B1LEDGER"]["ledger_equity_delta_sum"] == pytest.approx(4.0)
    assert buyer_equity["B1LEDGER"]["unrecorded_equity"] == pytest.approx(0.0)
    assert buyer_equity["B1LEDGER"]["reconciled"] is True
    assert buyer_report["reconciliation"]["equity_reconciled"] is True
    assert buyer_report["reconciliation"]["ledger_entry_count"] == 2
    buyer_entries = buyer_report["reconciliation"]["ledger_entries"]
    assert {entry["asset_type"] for entry in buyer_entries} == {"CASH", "EQUITY"}
    assert {entry["event_id"] for entry in buyer_entries} == {"trade-event-1"}
    assert sum(entry["delta"] for entry in buyer_entries if entry["asset_type"] == "CASH") == pytest.approx(-600.0)

    assert seller_report["cash"]["balance"] == pytest.approx(600.0)
    seller_cash = seller_report["reconciliation"]["cash"]
    assert seller_cash["ledger_cash_delta_sum"] == pytest.approx(600.0)
    assert seller_cash["unrecorded_cash"] == pytest.approx(0.0)
    assert seller_cash["reconciled"] is True
    seller_equity = {
        row["symbol"]: row for row in seller_report["reconciliation"]["equity"]
    }
    assert seller_equity["B1LEDGER"]["position_quantity"] == pytest.approx(6.0)
    assert seller_equity["B1LEDGER"]["ledger_equity_delta_sum"] == pytest.approx(-4.0)
    assert seller_equity["B1LEDGER"]["unrecorded_equity"] == pytest.approx(10.0)
    assert seller_equity["B1LEDGER"]["reconciled"] is False
    assert seller_report["reconciliation"]["equity_reconciled"] is False

    assert buyer_report["cash"]["balance"] + seller_report["cash"]["balance"] == pytest.approx(1_000.0)
    assert buyer_report["asset_side"]["total_reference_value"] == pytest.approx(1_000.0)
    assert seller_report["asset_side"]["total_reference_value"] == pytest.approx(1_500.0)
    assert "unrecorded_cash" in _warning_codes(buyer_report)
    assert "unrecorded_equity" in _warning_codes(seller_report)


def test_same_asset_pledged_in_active_contract_and_listed_is_not_locked_or_double_counted(
    isolated_room: str,
) -> None:
    pledgor = "user:pledgor"
    pledgee = "user:pledgee"
    create_account(pledgor, "user", initial_cash=1_000.0)
    create_account(pledgee, "user", initial_cash=0.0)
    upsert_security(symbol="B1PLEDGE", sector="TEST", status="TRADABLE", seed_price=20.0)
    record_trade(
        symbol="B1PLEDGE",
        price=20.0,
        quantity=5.0,
        occurred_at=datetime(2026, 6, 1, tzinfo=timezone.utc),
        event_id="pledge-quote-1",
    )
    _seed_position(pledgor, "B1PLEDGE", 10.0)

    # Active EQUITY contract: not settled, so the asset is still in the account
    # and is simultaneously offered for sale.  There is no collateral model.
    service = ContractService(SqliteEventStore())
    _active_contract(
        service,
        title="equity pledge agreement",
        transfers=[
            {
                "from": pledgor,
                "to": pledgee,
                "asset_type": "EQUITY",
                "symbol": "B1PLEDGE",
                "quantity": 5.0,
            }
        ],
        parties=[pledgor, pledgee],
        signers=[pledgor],
        actor_id=pledgor,
    )
    order_id, matches = submit_limit_order(
        account_id=pledgor,
        symbol="B1PLEDGE",
        side="SELL",
        price=25.0,
        quantity=4.0,
    )
    assert matches == []

    report = build_account_report(
        pledgor, now=datetime(2026, 6, 2, tzinfo=timezone.utc)
    )
    position = _position(report, "B1PLEDGE")
    # Neither the active contract nor the sell order removes quantity.
    assert position["quantity"] == pytest.approx(10.0)
    assert position["quote"]["price"] == pytest.approx(20.0)
    assert position["reference_value"] == pytest.approx(200.0)
    # Counted once on the asset side, not also as cash outflow or liability.
    assert report["asset_side"]["total_reference_value"] == pytest.approx(1_200.0)
    assert report["asset_side"]["positions_reference_value"] == pytest.approx(200.0)

    open_orders = report["open_orders"]
    assert open_orders["count"] == 1
    assert open_orders["sell_quantity_by_symbol"] == {"B1PLEDGE": pytest.approx(4.0)}
    assert open_orders["modeled_as_locks"] is False
    order_item = open_orders["items"][0]
    assert order_item["order_id"] == order_id
    assert order_item["side"] == "SELL"
    assert order_item["notional"] == pytest.approx(100.0)
    assert order_item["reserved_quantity"] is None
    assert order_item["reserved_cash"] is None

    inventory = report["obligations"]["contract_inventory"]
    assert inventory["involving_account"] == 1
    assert inventory["active_involving_account"] == 1
    assert report["obligations"]["payables"] is None
    assert report["obligations"]["receivables"] is None
    assert report["guarantees"]["max_loss"] is None
    assert report["guarantees"]["collateral"] is None
    assert report["guarantees"]["status"] == "unknown"
    assert report["net_worth"]["status"] == "unknown"
    assert report["net_worth"]["amount"] is None

    snap = get_snapshot(pledgor)
    assert snap.cash == pytest.approx(1_000.0)
    assert snap.positions["B1PLEDGE"] == pytest.approx(10.0)
    _json_safe(report)


@pytest.mark.parametrize(
    ("case", "expected_match"),
    [
        ("cash_inf", "Invalid account cash"),
        ("qty_inf", "Invalid position quantity for BADQ"),
        ("qty_negative", "Negative position quantity for BADQ"),
        ("price_inf", "Invalid price for BADP"),
        ("overflow", "Invalid account valuation"),
    ],
)
def test_non_finite_or_overflow_boundaries_raise_without_writes(
    isolated_room: str,
    case: str,
    expected_match: str,
) -> None:
    account = f"user:bad_{case}"
    create_account(account, "user", initial_cash=100.0)
    conn = get_connection()
    t0 = datetime(2026, 7, 1, tzinfo=timezone.utc).isoformat()
    if case == "cash_inf":
        with conn:
            conn.execute(
                "UPDATE accounts SET cash = ? WHERE account_id = ?",
                (float("inf"), account.lower()),
            )
    elif case == "qty_inf":
        _seed_position(account, "BADQ", float("inf"))
    elif case == "qty_negative":
        _seed_position(account, "BADQ", -1.0)
    elif case == "price_inf":
        _seed_position(account, "BADP", 1.0)
        with conn:
            conn.execute(
                "INSERT INTO market_trades(symbol, price, quantity, occurred_at, event_id) "
                "VALUES (?, ?, ?, ?, ?)",
                ("BADP", float("inf"), 1.0, t0, "bad-price-inf"),
            )
    elif case == "overflow":
        _seed_position(account, "BADP", 1e308)
        with conn:
            conn.execute(
                "INSERT INTO market_trades(symbol, price, quantity, occurred_at, event_id) "
                "VALUES (?, ?, ?, ?, ?)",
                ("BADP", 10.0, 1.0, t0, "overflow-price"),
            )

    before = _state_fingerprint(account)
    with pytest.raises(ValueError, match=expected_match):
        build_account_report(account, now=datetime(2026, 7, 2, tzinfo=timezone.utc))
    assert _state_fingerprint(account) == before


def test_discount_factor_applies_to_positions_and_matches_value_snapshot(
    isolated_room: str,
) -> None:
    account = "user:discount"
    create_account(account, "user", initial_cash=100.0)
    _seed_position(account, "DISC", 2.0)
    record_trade(
        symbol="DISC",
        price=50.0,
        quantity=3.0,
        occurred_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
        event_id="disc-quote",
    )
    report = build_account_report(
        account,
        discount_factor=0.5,
        now=datetime(2026, 8, 2, tzinfo=timezone.utc),
    )
    position = _position(report, "DISC")
    assert position["reference_value"] == pytest.approx(100.0)
    assert position["discounted_value"] == pytest.approx(50.0)
    assert position["valuation_contribution"] == pytest.approx(50.0)
    assert report["asset_side"]["positions_reference_value"] == pytest.approx(100.0)
    assert report["asset_side"]["positions_discounted_value"] == pytest.approx(50.0)
    assert report["asset_side"]["total_reference_value"] == pytest.approx(150.0)
    assert report["asset_side"]["discount_factor"] == pytest.approx(0.5)
    shared = value_snapshot(get_snapshot(account), discount_factor=0.5)
    assert shared.total_value == pytest.approx(150.0)

    before = _state_fingerprint(account)
    with pytest.raises(ValueError, match="discount_factor"):
        build_account_report(account, discount_factor=-0.1)
    with pytest.raises(ValueError, match="discount_factor"):
        build_account_report(account, discount_factor=float("nan"))
    assert _state_fingerprint(account) == before


def test_report_is_room_scoped(isolated_room: str) -> None:
    room_one = isolated_room
    account = "user:same_id"
    create_account(account, "user", initial_cash=123.0)

    room_two = f"{room_one}_other"
    token_two = room_id_var.set(room_two)
    try:
        init_schema()
        create_account(account, "user", initial_cash=999.0)
    finally:
        close_connection(room_two)
        room_id_var.reset(token_two)

    report = build_account_report(
        account, now=datetime(2026, 9, 1, tzinfo=timezone.utc)
    )
    assert report["room_id"] == room_one
    assert report["cash"]["balance"] == pytest.approx(123.0)
    assert get_snapshot(account).cash == pytest.approx(123.0)
