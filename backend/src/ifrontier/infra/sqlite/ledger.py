from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from ifrontier.infra.sqlite.db import get_connection, is_transaction_active
from ifrontier.infra.sqlite import rights as rights_db
from ifrontier.services.game_time import economic_now


@dataclass
class AccountSnapshot:
    account_id: str
    cash: float
    positions: Dict[str, float]
    caste_id: str | None = None
    status: str = "ACTIVE"
    total_valuation: float = 0.0


@dataclass
class ContractTransfer:
    from_account_id: str
    to_account_id: str
    asset_type: str  # CASH / EQUITY
    symbol: str  # CASH / 股票代码
    quantity: float


def create_account(account_id: str, owner_type: str, initial_cash: float = 0.0, caste_id: str | None = None) -> None:
    account_id = str(account_id).lower()
    conn = get_connection()
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO accounts(account_id, owner_type, cash, caste_id) VALUES (?, ?, ?, ?)",
            (account_id, owner_type, initial_cash, caste_id),
        )


def get_snapshot(account_id: str) -> AccountSnapshot:
    account_id = str(account_id).lower()
    conn = get_connection()
    cur = conn.cursor()

    row = cur.execute(
        "SELECT cash, caste_id, status, total_valuation FROM accounts WHERE account_id = ?", (account_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"account {account_id} does not exist")

    cash = float(row["cash"])
    caste_id = row["caste_id"]
    status = str(row["status"])
    total_valuation = float(row["total_valuation"])

    positions: Dict[str, float] = {}
    for prow in cur.execute(
        "SELECT symbol, quantity FROM positions WHERE account_id = ?", (account_id,)
    ):
        positions[str(prow["symbol"])] = float(prow["quantity"])

    return AccountSnapshot(
        account_id=account_id,
        cash=cash,
        positions=positions,
        caste_id=caste_id,
        status=status,
        total_valuation=total_valuation,
    )


def apply_trade_executed(
    *,
    buy_account_id: str,
    sell_account_id: str,
    symbol: str,
    price: float,
    quantity: float,
    event_id: str,
) -> None:
    if quantity <= 0 or price <= 0:
        raise ValueError("price and quantity must be positive")

    buy_account_id = str(buy_account_id).lower()
    sell_account_id = str(sell_account_id).lower()

    conn = get_connection()
    now = datetime.now(timezone.utc).isoformat()
    cost = price * quantity

    with conn:
        cur = conn.cursor()

        # Ensure accounts exist
        for acc_id in (buy_account_id, sell_account_id):
            cur.execute(
                "INSERT OR IGNORE INTO accounts(account_id, owner_type, cash) VALUES (?, ?, 0)",
                (acc_id, "user"),
            )

        # Check balances
        buy_cash = cur.execute(
            "SELECT cash FROM accounts WHERE account_id = ?", (buy_account_id,)
        ).fetchone()["cash"]
        sell_qty_row = cur.execute(
            "SELECT quantity FROM positions WHERE account_id = ? AND symbol = ?",
            (sell_account_id, symbol),
        ).fetchone()
        sell_qty = float(sell_qty_row["quantity"]) if sell_qty_row is not None else 0.0

        if buy_cash < cost - 1e-9:
            raise ValueError("insufficient cash for buyer")
        if sell_qty < quantity - 1e-9:
            raise ValueError("insufficient position for seller")

        # Buyer: -cash, +symbol
        _insert_ledger(cur, buy_account_id, "CASH", "CASH", -cost, event_id, now)
        _insert_ledger(cur, buy_account_id, "EQUITY", symbol, quantity, event_id, now)

        cur.execute(
            "UPDATE accounts SET cash = cash - ? WHERE account_id = ?",
            (cost, buy_account_id),
        )
        cur.execute(
            "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?) "
            "ON CONFLICT(account_id, symbol) DO UPDATE SET quantity = quantity + excluded.quantity",
            (buy_account_id, symbol, quantity),
        )

        # Seller: +cash, -symbol
        _insert_ledger(cur, sell_account_id, "CASH", "CASH", cost, event_id, now)
        _insert_ledger(cur, sell_account_id, "EQUITY", symbol, -quantity, event_id, now)

        cur.execute(
            "UPDATE accounts SET cash = cash + ? WHERE account_id = ?",
            (cost, sell_account_id),
        )
        cur.execute(
            "UPDATE positions SET quantity = quantity - ? WHERE account_id = ? AND symbol = ?",
            (quantity, sell_account_id, symbol),
        )

        # Safety checks: no negative balances
        for acc_id in (buy_account_id, sell_account_id):
            cash_row = cur.execute(
                "SELECT cash FROM accounts WHERE account_id = ?", (acc_id,)
            ).fetchone()
            if cash_row is None or float(cash_row["cash"]) < -1e-9:
                raise ValueError("negative cash balance after trade")

            neg_pos_row = cur.execute(
                "SELECT symbol, quantity FROM positions WHERE account_id = ? AND quantity < 0",
                (acc_id,),
            ).fetchone()
            if neg_pos_row is not None:
                raise ValueError("negative position after trade")


def spend_cash(*, account_id: str, amount: float, event_id: str, connection=None) -> None:
    if amount <= 0:
        raise ValueError("amount must be positive")

    account_id = str(account_id).lower()

    conn = connection if connection is not None else get_connection()
    now = datetime.now(timezone.utc).isoformat()

    def _do_spend(cur) -> None:
        cur.execute(
            "INSERT OR IGNORE INTO accounts(account_id, owner_type, cash) VALUES (?, ?, 0)",
            (account_id, "user"),
        )
        row = cur.execute(
            "SELECT cash FROM accounts WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        cash = float(row["cash"]) if row is not None else 0.0
        if cash < float(amount) - 1e-9:
            raise ValueError("insufficient cash")

        _insert_ledger(cur, account_id, "CASH", "CASH", -float(amount), str(event_id), now)
        cur.execute(
            "UPDATE accounts SET cash = cash - ? WHERE account_id = ?",
            (float(amount), account_id),
        )

    if connection is not None or is_transaction_active():
        _do_spend(conn.cursor())
    else:
        with conn:
            _do_spend(conn.cursor())


def _insert_ledger(cur, account_id: str, asset_type: str, symbol: str, delta: float, event_id: str, created_at: str) -> None:
    cur.execute(
        "INSERT INTO ledger_entries(entry_id, account_id, asset_type, symbol, delta, event_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (str(uuid4()), account_id, asset_type, symbol, delta, event_id, created_at),
    )


def apply_contract_transfers(*, transfers: List[ContractTransfer], event_id: str) -> None:
    if not transfers:
        raise ValueError("transfers must be non-empty")

    # Normalize account ids early
    transfers = [
        ContractTransfer(
            from_account_id=str(t.from_account_id).lower(),
            to_account_id=str(t.to_account_id).lower(),
            asset_type=str(t.asset_type).upper(),
            symbol=str(t.symbol),
            quantity=float(t.quantity),
        )
        for t in transfers
    ]

    for t in transfers:
        if t.quantity <= 0:
            raise ValueError("transfer quantity must be positive")
        if t.asset_type not in {"CASH", "EQUITY", "RIGHT"}:
            raise ValueError("unsupported asset_type")
        if t.asset_type == "RIGHT" and abs(float(t.quantity) - 1.0) > 1e-9:
            raise ValueError("right transfer quantity must be 1")
        if not t.symbol:
            raise ValueError("symbol is required")
        if not t.from_account_id or not t.to_account_id:
            raise ValueError("from_account_id and to_account_id are required")

    conn = get_connection()
    now = datetime.now(timezone.utc).isoformat()

    with conn:
        cur = conn.cursor()

        # Ensure accounts exist
        account_ids = set()
        for t in transfers:
            account_ids.add(t.from_account_id)
            account_ids.add(t.to_account_id)
        for acc_id in account_ids:
            cur.execute(
                "INSERT OR IGNORE INTO accounts(account_id, owner_type, cash) VALUES (?, ?, 0)",
                (acc_id, "user"),
            )

        # Pre-check: no overdraft / no negative positions
        right_now = economic_now()
        for t in transfers:
            if t.asset_type == "CASH":
                cash_row = cur.execute(
                    "SELECT cash FROM accounts WHERE account_id = ?",
                    (t.from_account_id,),
                ).fetchone()
                from_cash = float(cash_row["cash"]) if cash_row is not None else 0.0
                if from_cash < t.quantity - 1e-9:
                    raise ValueError("insufficient cash")
            elif t.asset_type == "EQUITY":
                pos_row = cur.execute(
                    "SELECT quantity FROM positions WHERE account_id = ? AND symbol = ?",
                    (t.from_account_id, t.symbol),
                ).fetchone()
                from_qty = float(pos_row["quantity"]) if pos_row is not None else 0.0
                if from_qty < t.quantity - 1e-9:
                    raise ValueError("insufficient position")
            else:
                right = rights_db.get_right_row(t.symbol)
                if (
                    right is None
                    or str(right["holder_id"]) != t.from_account_id
                    or str(right["status"]) not in {"ACTIVE", "LOCKED"}
                    or (
                        right.get("expires_at")
                        and datetime.fromisoformat(str(right["expires_at"]).replace("Z", "+00:00"))
                        <= right_now
                    )
                ):
                    raise ValueError("right unavailable")

        # Apply transfers
        for t in transfers:
            # from: -quantity
            _insert_ledger(cur, t.from_account_id, t.asset_type, t.symbol, -t.quantity, event_id, now)
            # to: +quantity
            _insert_ledger(cur, t.to_account_id, t.asset_type, t.symbol, t.quantity, event_id, now)

            if t.asset_type == "CASH":
                cur.execute(
                    "UPDATE accounts SET cash = cash - ? WHERE account_id = ?",
                    (t.quantity, t.from_account_id),
                )
                cur.execute(
                    "UPDATE accounts SET cash = cash + ? WHERE account_id = ?",
                    (t.quantity, t.to_account_id),
                )
            elif t.asset_type == "EQUITY":
                cur.execute(
                    "UPDATE positions SET quantity = quantity - ? WHERE account_id = ? AND symbol = ?",
                    (t.quantity, t.from_account_id, t.symbol),
                )
                cur.execute(
                    "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?) "
                    "ON CONFLICT(account_id, symbol) DO UPDATE SET quantity = quantity + excluded.quantity",
                    (t.to_account_id, t.symbol, t.quantity),
                )
            else:
                right = rights_db.get_right_row(t.symbol)
                if right is None or str(right["holder_id"]) != t.from_account_id:
                    raise ValueError("right unavailable")
                new_version = int(right["version"]) + 1
                cur.execute(
                    "UPDATE rights SET holder_id=?, status='ACTIVE', locked_by=NULL, "
                    "lock_expires_at=NULL, version=? WHERE credential_id=?",
                    (t.to_account_id, new_version, t.symbol),
                )
                right_event_id = f"{event_id}:RIGHT:{t.symbol}"
                if rights_db.get_right_event(right_event_id) is not None:
                    raise ValueError("right already transferred for this event")
                rights_db.insert_right_event(
                    event_id=right_event_id,
                    credential_id=t.symbol,
                    event_type="TRANSFERRED",
                    version=new_version,
                    occurred_at=right_now.isoformat(),
                    actor_id=t.from_account_id,
                    from_holder=t.from_account_id,
                    to_holder=t.to_account_id,
                    holder_id=t.from_account_id,
                )

        # Safety: no negative cash / positions
        for acc_id in account_ids:
            cash_row = cur.execute(
                "SELECT cash FROM accounts WHERE account_id = ?",
                (acc_id,),
            ).fetchone()
            if cash_row is None or float(cash_row["cash"]) < -1e-9:
                raise ValueError("negative cash balance after transfer")

            neg_pos_row = cur.execute(
                "SELECT symbol, quantity FROM positions WHERE account_id = ? AND quantity < 0",
                (acc_id,),
            ).fetchone()
            if neg_pos_row is not None:
                raise ValueError("negative position after transfer")


def list_ledger_entries(*, account_id: str, limit: int = 200, before: Optional[str] = None) -> List[Dict[str, Any]]:
    account_id = str(account_id).lower()
    conn = get_connection()
    cur = conn.cursor()

    q = (
        "SELECT entry_id, account_id, asset_type, symbol, delta, event_id, created_at "
        "FROM ledger_entries WHERE account_id = ? "
    )
    params: list[Any] = [str(account_id)]
    if before:
        q += "AND created_at < ? "
        params.append(str(before))
    q += "ORDER BY created_at DESC LIMIT ?"
    params.append(int(limit))

    rows = cur.execute(q, tuple(params)).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        out.append(
            {
                "entry_id": str(r["entry_id"]),
                "account_id": str(r["account_id"]),
                "asset_type": str(r["asset_type"]),
                "symbol": str(r["symbol"]),
                "delta": float(r["delta"]),
                "event_id": str(r["event_id"]),
                "created_at": str(r["created_at"]),
            }
        )
    return out
