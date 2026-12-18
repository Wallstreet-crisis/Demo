from __future__ import annotations

"""B1 read-only account decomposition and reconciliation report.

This module only reads the room-local SQLite snapshot.  It never writes
accounts, positions, orders, contracts, ledger entries or events, and it
never changes the bankruptcy thresholds in ``victory.py``.

The report is deliberately conservative about things the current model does
not represent:

* There is no reservation/lock/freeze table or column.  Open limit orders are
  intentions, not locked cash or positions.
* There is no structured payable/receivable/guarantee/collateral record with
  currency, due date, paid/remaining amount, trigger or coverage.  Contract
  ``terms_json``/``rules`` are general programmable clauses and are not
  statically interpreted (nor regex-scraped) here.  Those items are unknown,
  not zero.
* ``net_worth`` therefore cannot be computed: the asset side may be complete,
  but the liability/contingent side is unknown.  When market prices are
  missing, the asset side is incomplete as well.
"""

import json
import math
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional

from ifrontier.infra.sqlite.db import get_connection, is_transaction_active, room_id_var
from ifrontier.infra.sqlite.ledger import AccountSnapshot, get_snapshot, list_ledger_entries
from ifrontier.infra.sqlite.orders import list_open_orders_by_account
from ifrontier.services.valuation import value_snapshot
from ifrontier.services.victory import (
    BANKRUPTCY_REVIVAL_THRESHOLD,
    BANKRUPTCY_THRESHOLD,
)

REPORT_VERSION = "b1.v1"

# 经只读核实：当前程序没有冻结/预留/保证金/托管/抵押表或字段，撮合挂单也不锁定
# 现金或持仓。保留为显式常量，避免把前端字段或订单报价误当成锁资记录。
RESERVATION_MODEL_AVAILABLE = False

_ZERO_QTY_EPS = 1e-12
_RECONCILE_EPS = 1e-9
_DEFAULT_LEDGER_LIMIT = 200

_LOCK_SCHEMA_KEYWORDS = (
    "lock",
    "reserv",
    "freez",
    "frozen",
    "escrow",
    "collateral",
    "pledge",
    "margin",
)


# ---------------------------------------------------------------------------
# Small read helpers
# ---------------------------------------------------------------------------


def _utc_iso(value: Optional[datetime]) -> str:
    if value is None:
        value = datetime.now(timezone.utc)
    elif value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat()


def _validate_discount_factor(discount_factor: float) -> float:
    try:
        factor = float(discount_factor)
    except (TypeError, ValueError) as exc:
        raise ValueError("discount_factor must be a finite number >= 0") from exc
    if not math.isfinite(factor):
        raise ValueError("discount_factor must be finite and >= 0")
    if factor < 0:
        raise ValueError("discount_factor must be >= 0")
    return factor


def _validate_cash(raw_cash: Any) -> float:
    try:
        cash = float(raw_cash)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid account cash") from exc
    if not math.isfinite(cash):
        raise ValueError("Invalid account cash")
    return cash


def _validate_quantity(symbol: str, raw_quantity: Any) -> float:
    try:
        quantity = float(raw_quantity)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid position quantity for {symbol}") from exc
    if not math.isfinite(quantity):
        raise ValueError(f"Invalid position quantity for {symbol}")
    if quantity < 0:
        raise ValueError(f"Negative position quantity for {symbol}")
    return quantity


def _tolerance(*values: Optional[float]) -> float:
    magnitudes = [1.0]
    for value in values:
        if value is None:
            continue
        try:
            magnitudes.append(abs(float(value)))
        except (TypeError, ValueError):
            continue
    return _RECONCILE_EPS * max(magnitudes)


def _table_exists(conn: Any, table: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (str(table),),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _table_columns(conn: Any, table: str) -> List[str]:
    try:
        rows = conn.execute(f'PRAGMA table_info("{str(table).replace(chr(34), chr(34) * 2)}")').fetchall()
    except sqlite3.Error:
        return []
    return [str(row["name"]) for row in rows]


@contextmanager
def _read_snapshot(conn: Any) -> Iterator[None]:
    """Keep every SELECT in this report on one SQLite read snapshot.

    Starting a deferred ``BEGIN`` and rolling it back does not write to the
    database or change ``total_changes``.  If the caller already has a
    transaction open (or db.transaction() is active), reuse that snapshot
    instead of starting/ending a nested transaction.
    """

    started = False
    if not is_transaction_active() and not bool(getattr(conn, "in_transaction", False)):
        try:
            conn.execute("BEGIN")
            started = True
        except sqlite3.OperationalError:
            started = False
    try:
        yield
    finally:
        if started:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass


def _detect_lock_schema_markers(conn: Any) -> List[Dict[str, Any]]:
    """Return any table/column whose name looks like a lock/reservation model.

    The current schema returns an empty list.  Finding a name marker does not
    make this report deduct anything: interpretation of an unmodeled table is
    exactly what B1 must avoid.
    """

    markers: List[Dict[str, Any]] = []
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    except sqlite3.Error:
        return markers
    for row in rows:
        table = str(row["name"])
        table_lower = table.lower()
        # Transferable-right locks and certification-world guarantee/escrow
        # rows are not player cash/position reservations for this account
        # report: rights are verified through the rights registry, and
        # attestation case/bond escrow is service-side guarantee capacity
        # tracked by the certification domain (never a deduction from a
        # player's available cash).  The report must not invent a reservation
        # model for them.
        if table_lower in {"rights", "right_events"} or table_lower.startswith(
            "attestation_"
        ):
            continue
        table_hits = [keyword for keyword in _LOCK_SCHEMA_KEYWORDS if keyword in table_lower]
        if table_hits:
            markers.append(
                {
                    "kind": "table",
                    "table": table,
                    "name": table,
                    "matched_keywords": table_hits,
                }
            )
        for column in _table_columns(conn, table):
            column_lower = column.lower()
            column_hits = [
                keyword for keyword in _LOCK_SCHEMA_KEYWORDS if keyword in column_lower
            ]
            if column_hits:
                markers.append(
                    {
                        "kind": "column",
                        "table": table,
                        "name": column,
                        "matched_keywords": column_hits,
                    }
                )
    return markers


def _latest_trade(conn: Any, symbol: str) -> Optional[Dict[str, Any]]:
    # Same ordering as ifrontier.infra.sqlite.market.get_last_price().
    row = conn.execute(
        "SELECT price, quantity, occurred_at, event_id FROM market_trades "
        "WHERE symbol = ? ORDER BY occurred_at DESC, trade_id DESC LIMIT 1",
        (symbol,),
    ).fetchone()
    return dict(row) if row is not None else None


def _market_activity(conn: Any, symbol: str) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT COUNT(*) AS real_trade_count, COALESCE(SUM(quantity), 0.0) AS traded_quantity "
        "FROM market_trades WHERE symbol = ? AND quantity > 0 AND price > 0 "
        "AND event_id NOT LIKE 'genesis:%'",
        (symbol,),
    ).fetchone()
    count = int(row["real_trade_count"] or 0)
    return {
        "real_trade_count": count,
        "traded_quantity_total": float(row["traded_quantity"] or 0.0),
        "has_real_trade": count > 0,
    }


def _load_quote(conn: Any, symbol: str, *, require_valid: bool) -> Dict[str, Any]:
    """Load the last quote and distinguish missing, zero, invalid and real.

    ``require_valid`` is True for positions that enter the valuation and False
    for zero/tiny rows that the shared valuator ignores.  A corrupt price on
    an ignored zero row must not fail the whole account report.
    """

    activity = _market_activity(conn, symbol)
    raw = _latest_trade(conn, symbol)
    if raw is None:
        return {
            "status": "missing",
            "price": None,
            "occurred_at": None,
            "quantity": None,
            "event_id": None,
            "is_genesis_marker": False,
            "is_real_trade": False,
            "market_activity": activity,
        }

    try:
        quantity = float(raw["quantity"])
    except (TypeError, ValueError):
        quantity = None
    event_id = str(raw["event_id"]) if raw["event_id"] is not None else ""
    is_genesis_marker = (
        (quantity is not None and quantity == 0.0)
        or event_id.lower().startswith("genesis:")
    )

    try:
        price = float(raw["price"])
    except (TypeError, ValueError) as exc:
        if require_valid:
            raise ValueError(f"Invalid price for {symbol}") from exc
        return {
            "status": "invalid",
            "price": None,
            "occurred_at": str(raw["occurred_at"]) if raw["occurred_at"] is not None else None,
            "quantity": quantity,
            "event_id": event_id or None,
            "is_genesis_marker": is_genesis_marker,
            "is_real_trade": False,
            "market_activity": activity,
        }
    if not math.isfinite(price):
        if require_valid:
            raise ValueError(f"Invalid price for {symbol}")
        return {
            "status": "invalid",
            "price": None,
            "occurred_at": str(raw["occurred_at"]) if raw["occurred_at"] is not None else None,
            "quantity": quantity,
            "event_id": event_id or None,
            "is_genesis_marker": is_genesis_marker,
            "is_real_trade": False,
            "market_activity": activity,
        }
    if price < 0:
        # record_trade() only accepts positive prices.  A negative price is
        # corrupt data, not a valid "zero" quote.
        if require_valid:
            raise ValueError(f"Invalid price for {symbol}")
        return {
            "status": "invalid",
            "price": None,
            "occurred_at": str(raw["occurred_at"]) if raw["occurred_at"] is not None else None,
            "quantity": quantity,
            "event_id": event_id or None,
            "is_genesis_marker": is_genesis_marker,
            "is_real_trade": False,
            "market_activity": activity,
        }

    status = "zero" if price == 0.0 else "available"
    is_real_trade = bool(
        quantity is not None
        and quantity > 0.0
        and price > 0.0
        and not is_genesis_marker
    )
    return {
        "status": status,
        "price": price,
        "occurred_at": str(raw["occurred_at"]) if raw["occurred_at"] is not None else None,
        "quantity": quantity,
        "event_id": event_id or None,
        "is_genesis_marker": is_genesis_marker,
        "is_real_trade": is_real_trade,
        "market_activity": activity,
    }


def _securities_configured(conn: Any) -> bool:
    if not _table_exists(conn, "securities"):
        return False
    try:
        return conn.execute("SELECT 1 FROM securities LIMIT 1").fetchone() is not None
    except sqlite3.Error:
        return False


def _security_info(conn: Any, symbol: str, *, securities_configured: bool) -> Dict[str, Any]:
    lookup = symbol.strip().upper()
    security_status: Optional[str] = None
    listed = False
    if _table_exists(conn, "securities"):
        try:
            row = conn.execute(
                "SELECT status FROM securities WHERE symbol = ?", (lookup,)
            ).fetchone()
        except sqlite3.Error:
            row = None
        if row is not None:
            listed = True
            security_status = str(row["status"]).strip().upper()

    company_state: Optional[str] = None
    company_state_at: Optional[str] = None
    if _table_exists(conn, "company_history"):
        try:
            row = conn.execute(
                "SELECT state, occurred_at FROM company_history "
                "WHERE symbol = ? ORDER BY seq DESC LIMIT 1",
                (lookup,),
            ).fetchone()
        except sqlite3.Error:
            row = None
        if row is not None:
            company_state = str(row["state"]).strip().upper()
            company_state_at = str(row["occurred_at"]) if row["occurred_at"] is not None else None

    if securities_configured:
        tradable = listed and security_status == "TRADABLE"
    else:
        # Mirrors securities.assert_symbol_tradable(): without a configured
        # pool it does not reject a symbol.
        tradable = True

    if not listed and securities_configured:
        note = "标的不在 securities 池中；没有当前可交易状态，历史报价（如有）仍可用于参考估值。"
    elif company_state == "EXITED":
        note = "发行主体已 EXITED，证券已停牌；停牌/退市只阻止新下单，历史最后成交价仍用于参考估值。"
    elif security_status == "HALTED":
        note = "证券当前 HALTED；停牌只阻止新下单，历史最后成交价仍用于参考估值。"
    else:
        note = "可交易状态只影响新下单；参考估值统一采用该标的最后成交价。"

    return {
        "symbol": symbol,
        "listed": listed,
        "status": security_status,
        "tradable": bool(tradable),
        "company_state": company_state,
        "company_state_observed_at": company_state_at,
        "note": note,
    }


def _parse_party_tokens(raw: Any) -> tuple[set[str], bool]:
    """Parse a stored party list structurally (never contract text)."""

    if raw is None or raw == "":
        return set(), False
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return set(), True
    if not isinstance(parsed, list):
        return set(), True
    tokens: set[str] = set()
    for item in parsed:
        if isinstance(item, dict):
            for key in ("party_id", "actor_id", "id"):
                value = item.get(key)
                if value is not None:
                    tokens.add(str(value).strip().lower())
                    break
        elif item is not None:
            tokens.add(str(item).strip().lower())
    return tokens, False


_CONTRACT_INVOLVING_COLUMNS = (
    "contract_id",
    "status",
    "title",
    "parties_json",
    "required_signers_json",
    "invited_parties_json",
    "signed_parties_json",
    "creator_id",
    "trigger_policy_json",
    "terms_json",
    "rule_state_json",
    "created_at",
    "activated_at",
    "updated_at",
    "kind",
    "has_rules",
)

# Party JSON is expected to be a JSON array.  A NULL/empty value is "absent"
# (no parse error); anything that is not valid JSON or not an array is a parse
# error, matching ``_parse_party_tokens``.  These predicates are duplicated in
# schema.py's partial index definitions (a comment there points back here); if
# they ever drift the query only loses the index and still returns the same
# count.
_CONTRACT_PARTY_JSON_FIELD_ERRORS = (
    "(parties_json IS NOT NULL AND parties_json <> '' AND "
    "CASE WHEN json_valid(parties_json) = 0 THEN 1 "
    "WHEN json_type(parties_json) <> 'array' THEN 1 ELSE 0 END = 1)",
    "(signed_parties_json IS NOT NULL AND signed_parties_json <> '' AND "
    "CASE WHEN json_valid(signed_parties_json) = 0 THEN 1 "
    "WHEN json_type(signed_parties_json) <> 'array' THEN 1 ELSE 0 END = 1)",
    "(invited_parties_json IS NOT NULL AND invited_parties_json <> '' AND "
    "CASE WHEN json_valid(invited_parties_json) = 0 THEN 1 "
    "WHEN json_type(invited_parties_json) <> 'array' THEN 1 ELSE 0 END = 1)",
    "(required_signers_json IS NOT NULL AND required_signers_json <> '' AND "
    "CASE WHEN json_valid(required_signers_json) = 0 THEN 1 "
    "WHEN json_type(required_signers_json) <> 'array' THEN 1 ELSE 0 END = 1)",
)

_CONTRACT_PARTY_JSON_ERROR_PREDICATE = " OR ".join(
    _CONTRACT_PARTY_JSON_FIELD_ERRORS
)

# JSON escapes ("\\uXXXX", "\\\"", ...) mean the raw-text prefilter may not see
# the decoded token; when any party field contains a backslash the candidate
# helper declines and the callers use the exact full-scan path.
_CONTRACT_PARTY_JSON_ESCAPED_PREDICATE = (
    "instr(parties_json, char(92)) > 0 "
    "OR instr(signed_parties_json, char(92)) > 0 "
    "OR instr(invited_parties_json, char(92)) > 0 "
    "OR instr(required_signers_json, char(92)) > 0"
)

_CONTRACT_CANDIDATE_SQL = (
    f"SELECT {', '.join(_CONTRACT_INVOLVING_COLUMNS)} FROM contracts WHERE "
    "instr(lower(COALESCE(creator_id, '')), ?) > 0 "
    "OR instr(lower(COALESCE(parties_json, '')), ?) > 0 "
    "OR instr(lower(COALESCE(required_signers_json, '')), ?) > 0 "
    "OR instr(lower(COALESCE(invited_parties_json, '')), ?) > 0 "
    "OR instr(lower(COALESCE(signed_parties_json, '')), ?) > 0 "
    "ORDER BY rowid ASC"
)


def _raw_candidate_safe(normalized: str) -> bool:
    """Whether a raw-text ``instr`` prefilter is exact for this account token.

    Tokens containing quotes/backslashes/control characters could be escaped in
    JSON, and non-ASCII characters can be escaped or folded differently by
    SQLite's ASCII-only ``lower()``.  For those (unusual) ids callers use the
    original full scan instead of the SQL prefilter.
    """

    return bool(normalized) and all(
        0x20 <= ord(char) <= 0x7E and char not in '"\\' for char in normalized
    )


def _contract_candidate_rows(conn: Any, account_id: Any) -> Optional[List[Any]]:
    """Raw contract rows that may mention *account_id*, or ``None``.

    The SQL filter is a superset of both the account report's token parser and
    the explanation helpers' token comparison: it matches the lowercased token
    anywhere in the creator or four party JSON texts.  Callers still run their
    exact Python parsing on the returned rows, so false positives are filtered
    out.  ``None`` means "use the original full scan" (non-ASCII/escaped ids,
    absent/incompatible JSON functions, old table shape, or party JSON that
    contains JSON escapes).
    """

    account_norm = str(account_id).strip().lower()
    if not _raw_candidate_safe(account_norm):
        return None
    try:
        escaped = conn.execute(
            f"SELECT 1 FROM contracts WHERE {_CONTRACT_PARTY_JSON_ESCAPED_PREDICATE} LIMIT 1"
        ).fetchone()
        if escaped is not None:
            return None
        return conn.execute(
            _CONTRACT_CANDIDATE_SQL, (account_norm,) * 5
        ).fetchall()
    except sqlite3.Error:
        return None


def _contract_status_counts(conn: Any) -> tuple[int, int]:
    """(total, active_total) using the covering status index."""

    rows = conn.execute(
        "SELECT status, COUNT(*) AS entry_count FROM contracts GROUP BY status"
    ).fetchall()
    total = sum(int(row["entry_count"] or 0) for row in rows)
    active_total = sum(
        int(row["entry_count"] or 0)
        for row in rows
        if str(row["status"] or "").strip().upper() == "ACTIVE"
    )
    return total, active_total


def _contract_parse_error_count(conn: Any) -> int:
    """Count per-field malformed/non-list party JSON values.

    ``parse_errors`` counts *fields*, not rows: a contract with two bad party
    fields contributes 2.  The partial index ``idx_contracts_party_json_errors``
    narrows the scan to rows with at least one bad field; the SUM then applies
    the same per-field predicate as ``_parse_party_tokens``.  Without the index
    this is still the same aggregate over the whole table.
    """

    per_field = " + ".join(
        f"CASE WHEN {condition} THEN 1 ELSE 0 END"
        for condition in _CONTRACT_PARTY_JSON_FIELD_ERRORS
    )
    row = conn.execute(
        f"SELECT COALESCE(SUM({per_field}), 0) AS error_count FROM contracts "
        f"WHERE {_CONTRACT_PARTY_JSON_ERROR_PREDICATE}"
    ).fetchone()
    return int(row["error_count"] or 0)


def _contract_inventory_view(
    *,
    rows: List[Any],
    total: int,
    active_total: int,
    parse_errors: int,
    account_norm: str,
) -> Dict[str, Any]:
    """Build the inventory from candidate rows plus SQL-computed totals.

    Only involved rows are parsed; totals and ``parse_errors`` come from the
    SQL aggregates above (``parse_errors`` counts exactly the same per-field
    conditions as ``_parse_party_tokens`` flags).  The returned object is the
    same shape and text as the legacy full scan.
    """

    involving = 0
    active_involving = 0
    involving_by_status: Dict[str, int] = {}
    for row in rows:
        status = str(row["status"] or "").strip().upper()
        tokens: set[str] = set()
        creator = str(row["creator_id"] or "").strip().lower()
        if creator:
            tokens.add(creator)
        for field in (
            "parties_json",
            "signed_parties_json",
            "invited_parties_json",
            "required_signers_json",
        ):
            parsed, _had_error = _parse_party_tokens(row[field])
            tokens.update(parsed)
        if account_norm and account_norm in tokens:
            involving += 1
            involving_by_status[status or "UNKNOWN"] = (
                involving_by_status.get(status or "UNKNOWN", 0) + 1
            )
            if status == "ACTIVE":
                active_involving += 1
    return {
        "available": True,
        "source": "contracts",
        "total": total,
        "involving_account": involving,
        "active_total": active_total,
        "active_involving_account": active_involving,
        "involving_by_status": dict(sorted(involving_by_status.items())),
        "parse_errors": parse_errors,
        "matching": (
            "exact lowercased account id in parties/signed_parties/invited_parties/"
            "required_signers/creator_id"
        ),
        "note": (
            "仅按当事人/签署/邀请/创建者字段做精确 ID 计数；不读取、不解析 "
            "terms_json/rules，也不把条款文字折算成金额。计数不代表债务金额、"
            "到期日或担保范围。"
        ),
    }


def _contract_inventory_full_scan(conn: Any, account_id: str) -> Dict[str, Any]:
    """Original full-scan inventory (fallback and exact reference)."""

    account_norm = str(account_id).strip().lower()
    try:
        rows = conn.execute(
            "SELECT status, parties_json, signed_parties_json, invited_parties_json, "
            "required_signers_json, creator_id FROM contracts"
        ).fetchall()
    except sqlite3.Error:
        rows = []

    total = len(rows)
    active_total = 0
    involving = 0
    active_involving = 0
    involving_by_status: Dict[str, int] = {}
    parse_errors = 0

    for row in rows:
        status = str(row["status"] or "").strip().upper()
        if status == "ACTIVE":
            active_total += 1
        tokens: set[str] = set()
        creator = str(row["creator_id"] or "").strip().lower()
        if creator:
            tokens.add(creator)
        for field in (
            "parties_json",
            "signed_parties_json",
            "invited_parties_json",
            "required_signers_json",
        ):
            parsed, had_error = _parse_party_tokens(row[field])
            tokens.update(parsed)
            if had_error:
                parse_errors += 1
        if account_norm and account_norm in tokens:
            involving += 1
            involving_by_status[status or "UNKNOWN"] = (
                involving_by_status.get(status or "UNKNOWN", 0) + 1
            )
            if status == "ACTIVE":
                active_involving += 1

    return {
        "available": True,
        "source": "contracts",
        "total": total,
        "involving_account": involving,
        "active_total": active_total,
        "active_involving_account": active_involving,
        "involving_by_status": dict(sorted(involving_by_status.items())),
        "parse_errors": parse_errors,
        "matching": (
            "exact lowercased account id in parties/signed_parties/invited_parties/"
            "required_signers/creator_id"
        ),
        "note": (
            "仅按当事人/签署/邀请/创建者字段做精确 ID 计数；不读取、不解析 "
            "terms_json/rules，也不把条款文字折算成金额。计数不代表债务金额、"
            "到期日或担保范围。"
        ),
    }


def _contract_inventory(
    conn: Any,
    account_id: str,
    *,
    candidates: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    if not _table_exists(conn, "contracts"):
        return {
            "available": False,
            "source": "contracts",
            "total": None,
            "involving_account": None,
            "active_total": None,
            "active_involving_account": None,
            "involving_by_status": None,
            "parse_errors": None,
            "matching": "exact lowercased account id in party/signer/inviter/creator fields",
            "note": "contracts 表不存在，无法统计；本报告不会从其他文本推断义务。",
        }

    account_norm = str(account_id).strip().lower()
    try:
        total, active_total = _contract_status_counts(conn)
        parse_errors = _contract_parse_error_count(conn)
        if candidates is None:
            candidates = _contract_candidate_rows(conn, account_id)
        elif not isinstance(candidates, list):
            candidates = list(candidates)
        if candidates is not None:
            return _contract_inventory_view(
                rows=candidates,
                total=total,
                active_total=active_total,
                parse_errors=parse_errors,
                account_norm=account_norm,
            )
    except sqlite3.Error:
        pass
    # Non-ASCII/escaped ids, JSON1 unavailable, old table shape, or missing
    # index on an incompatible query: use the original full-scan behaviour.
    return _contract_inventory_full_scan(conn, account_id)


def _ledger_reconciliation(
    conn: Any,
    *,
    account_id: str,
    snap: AccountSnapshot,
    cash: float,
    ledger_limit: int,
) -> Dict[str, Any]:
    """Build cash/equity ledger reconciliation, entries list and summary."""

    rows = conn.execute(
        "SELECT asset_type, symbol, COUNT(*) AS entry_count, COALESCE(SUM(delta), 0.0) AS delta_sum "
        "FROM ledger_entries WHERE account_id = ? GROUP BY asset_type, symbol",
        (account_id,),
    ).fetchall()

    cash_ledger_sum = 0.0
    equity_ledger: Dict[str, float] = {}
    total_entry_count = 0
    for row in rows:
        asset_type = str(row["asset_type"] or "").strip().upper()
        entry_count = int(row["entry_count"] or 0)
        total_entry_count += entry_count
        if asset_type == "CASH":
            cash_ledger_sum += float(row["delta_sum"] or 0.0)
        elif asset_type == "EQUITY":
            symbol = str(row["symbol"])
            equity_ledger[symbol] = equity_ledger.get(symbol, 0.0) + float(row["delta_sum"] or 0.0)

    if not math.isfinite(cash_ledger_sum):
        raise ValueError("Invalid ledger cash sum")

    unrecorded_cash = cash - cash_ledger_sum
    if not math.isfinite(unrecorded_cash):
        raise ValueError("Invalid account cash reconciliation")
    cash_reconciled = abs(unrecorded_cash) <= _tolerance(cash, cash_ledger_sum)
    cash_reconciliation = {
        "book_cash": cash,
        "ledger_cash_delta_sum": float(cash_ledger_sum),
        "unrecorded_cash": float(unrecorded_cash),
        "reconciled": bool(cash_reconciled),
        "status": (
            "fully_ledgered"
            if cash_reconciled
            else "unrecorded_opening_or_direct_adjustment"
        ),
        "note": (
            "账面现金可逐笔追到 ledger_entries 的 CASH 分录。unrecorded_cash = "
            "账面现金 - CASH 分录合计，通常是 create_account 的期初资金或绕过"
            "账本的直接写入，不等同于利润或损失。当前没有收入/融资分类，"
            "借入本金是真实可花费现金，但不是利润。"
        ),
    }

    positions = snap.positions or {}
    symbols = sorted(set(positions.keys()) | set(equity_ledger.keys()))
    equity_rows: List[Dict[str, Any]] = []
    unrecorded_equity: Dict[str, float] = {}
    all_equity_reconciled = True
    for symbol in symbols:
        try:
            position_qty = float(positions.get(symbol, 0.0))
        except (TypeError, ValueError):
            position_qty = 0.0
        ledger_delta = float(equity_ledger.get(symbol, 0.0))
        unrecorded = position_qty - ledger_delta
        reconciled = abs(unrecorded) <= _tolerance(position_qty, ledger_delta)
        if not reconciled:
            all_equity_reconciled = False
            unrecorded_equity[symbol] = float(unrecorded)
        equity_rows.append(
            {
                "symbol": symbol,
                "position_quantity": position_qty,
                "ledger_equity_delta_sum": ledger_delta,
                "unrecorded_equity": float(unrecorded),
                "reconciled": bool(reconciled),
            }
        )

    effective_limit = max(1, min(int(ledger_limit or _DEFAULT_LEDGER_LIMIT), 1000))
    entries = list_ledger_entries(account_id=account_id, limit=effective_limit)
    summary = {
        "cash_reconciled": bool(cash_reconciled),
        "equity_reconciled": bool(all_equity_reconciled),
        "unrecorded_cash": float(unrecorded_cash),
        "unrecorded_equity": dict(sorted(unrecorded_equity.items())),
    }
    return {
        "cash": cash_reconciliation,
        "equity": equity_rows,
        "summary": summary,
        "equity_reconciled": bool(all_equity_reconciled),
        "unrecorded_equity": unrecorded_equity,
        "ledger_entry_count": total_entry_count,
        "ledger_entries": entries,
        "ledger_entries_truncated": total_entry_count > len(entries),
        "note": (
            "持仓与 EQUITY 分录按 symbol 对账；未入账差额通常来自期初持仓或直接"
            "写入（例如 debug 初始持仓、market_maker daily_regen）。差额不是"
            "利润，也不自动代表错误。"
        ),
    }


def _open_orders(
    conn: Any,
    *,
    account_id: str,
    available_cash: float,
) -> Dict[str, Any]:
    if not _table_exists(conn, "orders"):
        return {
            "available": False,
            "modeled_as_locks": False,
            "count": None,
            "items": None,
            "buy_notional_total": None,
            "sell_quantity_by_symbol": None,
            "cash_exposure_exceeds_available_cash": None,
            "note": "orders 表不存在，无法读取挂单；本报告不推断锁资。",
        }

    try:
        total = int(
            conn.execute(
                "SELECT COUNT(*) FROM orders WHERE account_id = ? AND order_type = 'LIMIT' "
                "AND status IN ('OPEN', 'PARTIAL_FILLED')",
                (str(account_id).strip().lower(),),
            ).fetchone()[0]
            or 0
        )
    except sqlite3.Error:
        total = 0

    orders = list_open_orders_by_account(account_id=account_id, limit=200)
    items: List[Dict[str, Any]] = []
    buy_notional_total = 0.0
    buy_notional_valid = True
    sell_qty: Dict[str, float] = {}
    for order in orders:
        try:
            price = float(order.price)
            remaining = float(order.quantity_remaining)
        except (TypeError, ValueError):
            price = float("nan")
            remaining = float("nan")
        notional = price * remaining
        if not math.isfinite(notional):
            notional_value: Optional[float] = None
            if order.side == "BUY":
                buy_notional_valid = False
        else:
            notional_value = float(notional)
        if order.side == "BUY" and notional_value is not None:
            buy_notional_total += notional_value
        elif order.side == "SELL":
            if math.isfinite(remaining):
                symbol = str(order.symbol)
                sell_qty[symbol] = sell_qty.get(symbol, 0.0) + float(remaining)
        items.append(
            {
                "order_id": order.order_id,
                "symbol": order.symbol,
                "side": order.side,
                "order_type": order.order_type,
                "price": price if math.isfinite(price) else None,
                "quantity_remaining": remaining if math.isfinite(remaining) else None,
                "created_at": order.created_at,
                "notional": notional_value,
                # Current orders table has no reservation fields; matching
                # inserts an order and only debits/credits on a fill.
                "reserved_cash": None,
                "reserved_quantity": None,
            }
        )

    if not buy_notional_valid:
        buy_total: Optional[float] = None
        exceeds: Optional[bool] = None
    else:
        buy_total = float(buy_notional_total)
        if not math.isfinite(buy_total):
            buy_total = None
            exceeds = None
        else:
            exceeds = bool(
                buy_total > float(available_cash) + _tolerance(buy_total, available_cash)
            )

    return {
        "available": True,
        "modeled_as_locks": False,
        "count": total,
        "item_count": len(items),
        "truncated": total > len(items),
        "items": items,
        "buy_notional_total": buy_total,
        "sell_quantity_by_symbol": dict(sorted(sell_qty.items())),
        "cash_exposure_exceeds_available_cash": exceeds,
        "note": (
            "orders 表中的未成交限价单只是委托意向；当前撮合在下单时不冻结"
            "现金或持仓，成交时才走 ledger。因此本报告不把挂单从可用现金或"
            "持仓中扣减。若全部 BUY 成交所需现金超过可用现金，报告只标出"
            "overcommit 风险，不改变下单行为。"
        ),
    }


# ---------------------------------------------------------------------------
# Public report
# ---------------------------------------------------------------------------


def build_account_report(
    account_id: str,
    *,
    discount_factor: float = 1.0,
    now: Optional[datetime] = None,
    ledger_limit: int = _DEFAULT_LEDGER_LIMIT,
    _contract_candidates: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    """Return a read-only decomposition/reconciliation report for one account.

    The returned object is JSON-serializable and contains no NaN/Infinity.
    It does not write accounts/positions/orders/contracts/ledger/events and
    does not call settlement or broadcast anything.

    ``_contract_candidates`` is an internal read-path optimisation only: a
    caller that already fetched the raw contract rows mentioning this account
    (``explain_account_period``) may pass them so the contract candidate scan
    is not repeated.  The inventory output and all report fields are identical
    to the default path.
    """

    factor = _validate_discount_factor(discount_factor)
    valuation_time = _utc_iso(now)
    room_id = str(room_id_var.get())
    effective_ledger_limit = max(1, min(int(ledger_limit or _DEFAULT_LEDGER_LIMIT), 1000))

    conn = get_connection()
    warnings: List[Dict[str, str]] = []

    with _read_snapshot(conn):
        try:
            snap = get_snapshot(account_id)
        except ValueError:
            raise
        except (TypeError, OverflowError) as exc:
            # SQLite stores NaN as NULL; legacy/corrupt NULL cash, quantity or
            # total_valuation reaches get_snapshot as None.  Report a clear
            # ValueError instead of leaking a float() TypeError.
            raise ValueError("Invalid account snapshot") from exc
        cash = _validate_cash(snap.cash)

        stored_total: Optional[float]
        try:
            raw_stored_total = float(snap.total_valuation)
        except (TypeError, ValueError):
            raw_stored_total = float("nan")
        if math.isfinite(raw_stored_total):
            stored_total = raw_stored_total
        else:
            stored_total = None
            warnings.append(
                {
                    "code": "invalid_stored_total_valuation",
                    "message": "accounts.total_valuation 不是有限数；报告不采用该存储值。",
                }
            )

        lock_markers = _detect_lock_schema_markers(conn)
        if lock_markers:
            lock_model = {
                "modeled": False,
                "reservation_model_available": RESERVATION_MODEL_AVAILABLE,
                "detected_schema_markers": lock_markers,
                "deducted": 0.0,
                "reserved": None,
                "note": (
                    "数据库中出现疑似冻结/预留/抵押的表或字段，但当前程序没有"
                    "可安全解释并扣减的模型。本报告不扣减，也不猜测其余额；"
                    "可用现金可能被高估。"
                ),
            }
            warnings.append(
                {
                    "code": "unmodeled_reservation_markers",
                    "message": "检测到疑似锁资 schema 标记，但未建模，未做扣减。",
                }
            )
        else:
            lock_model = {
                "modeled": False,
                "reservation_model_available": RESERVATION_MODEL_AVAILABLE,
                "detected_schema_markers": [],
                "deducted": 0.0,
                "reserved": None,
                "note": (
                    "当前 schema 不存在冻结/预留/保证金/托管/抵押表或字段，"
                    "撮合挂单也不锁定资金。可用现金按账面现金列示且不扣减；"
                    "无法识别未建模的场外冻结、质押或司法冻结。"
                ),
            }
            warnings.append(
                {
                    "code": "no_reservation_model",
                    "message": "当前没有冻结/预留模型；可用现金不扣减，且无法识别未建模冻结。",
                }
            )

        available_cash = float(cash)
        available_block = {
            "amount": available_cash,
            "deducted": 0.0,
            "reserved": None,
            "modeled": False,
            "status": (
                "schema_markers_present_but_unmodeled"
                if lock_markers
                else "no_reservation_model"
            ),
            "lock_model": lock_model,
            "note": (
                "只扣除本账户确实已锁定/预留的金额；当前程序不存在可核实的"
                "锁资记录，因此不扣减任何金额。reserved=null 表示未知/未建模，"
                "不是零。已有转入托管账户的资金本来就不在本账户 cash 中，"
                "不会重复扣减。"
            ),
        }

        # --- positions, quotes and asset side --------------------------------
        missing_prices: List[str] = []
        zero_priced_symbols: List[str] = []
        skipped_positions: List[str] = []
        thin_quote_symbols: List[str] = []
        positions_out: List[Dict[str, Any]] = []
        positions_reference_value = 0.0
        positions_discounted_value = 0.0
        securities_configured = _securities_configured(conn)

        for raw_symbol, raw_qty in (snap.positions or {}).items():
            symbol = str(raw_symbol)
            quantity = _validate_quantity(symbol, raw_qty)
            negligible = abs(quantity) < _ZERO_QTY_EPS
            included = not negligible
            quote = _load_quote(conn, symbol, require_valid=included)
            security = _security_info(
                conn, symbol, securities_configured=securities_configured
            )

            reference_value: Optional[float] = None
            discounted_value: Optional[float] = None
            contribution = 0.0
            price = quote["price"]
            if price is not None:
                product = quantity * float(price)
                if not math.isfinite(product):
                    if included:
                        raise ValueError("Invalid account valuation")
                else:
                    reference_value = float(product)
                    if included:
                        discounted = reference_value * factor
                        if not math.isfinite(discounted):
                            raise ValueError("Invalid account valuation")
                        discounted_value = float(discounted)
                        contribution = float(discounted)
                    else:
                        discounted = reference_value * factor
                        discounted_value = (
                            float(discounted) if math.isfinite(discounted) else None
                        )

            thin_last_trade = False
            if included:
                positions_reference_value += reference_value or 0.0
                positions_discounted_value += contribution
                if not math.isfinite(positions_reference_value) or not math.isfinite(
                    positions_discounted_value
                ):
                    raise ValueError("Invalid account valuation")
                if quote["status"] == "missing":
                    missing_prices.append(symbol)
                    warnings.append(
                        {
                            "code": f"missing_price:{symbol}",
                            "message": f"{symbol} 没有可解释的成交价；参考值与净值未知，"
                            "不能据此判定出局。",
                        }
                    )
                elif quote["status"] == "zero":
                    zero_priced_symbols.append(symbol)
                    warnings.append(
                        {
                            "code": f"zero_price:{symbol}",
                            "message": f"{symbol} 最后报价为 0；这是已知零价，不是缺价，"
                            "按 0 计入参考值。",
                        }
                    )
                if quote["is_genesis_marker"]:
                    warnings.append(
                        {
                            "code": f"genesis_quote:{symbol}",
                            "message": f"{symbol} 仅有 quantity=0 的创世/定标记录；该价格可作"
                            "参考价，但不代表真实成交量或经济复苏。",
                        }
                    )
                last_qty = quote.get("quantity")
                if (
                    quote["status"] in ("available", "zero")
                    and last_qty is not None
                    and float(last_qty) < quantity
                ):
                    thin_last_trade = True
                    thin_quote_symbols.append(symbol)
                    if quote["is_real_trade"]:
                        warnings.append(
                            {
                                "code": f"thin_quote:{symbol}",
                                "message": f"{symbol} 最后一笔成交数量小于持仓；一笔极小成交"
                                "会按最后成交价重估全部持仓。",
                            }
                        )
            else:
                skipped_positions.append(symbol)
                warnings.append(
                    {
                        "code": f"skipped_position:{symbol}",
                        "message": f"{symbol} 数量为 0 或极小（<1e-12），不进入估值，"
                        "与共享估值器一致；其报价不影响缺价判断。",
                    }
                )

            if security["company_state"] == "EXITED":
                warnings.append(
                    {
                        "code": f"company_exited:{symbol}",
                        "message": f"{symbol} 发行主体已 EXITED；历史报价仍用于参考估值，"
                        "但不代表可交易或可交割。",
                    }
                )
            elif security["status"] == "HALTED":
                warnings.append(
                    {
                        "code": f"security_halted:{symbol}",
                        "message": f"{symbol} 当前 HALTED；历史报价仍用于参考估值。",
                    }
                )

            positions_out.append(
                {
                    "symbol": symbol,
                    "quantity": quantity,
                    "included_in_valuation": included,
                    "excluded_reason": (
                        "zero_or_tiny_quantity" if not included else None
                    ),
                    "quote": quote,
                    "reference_value": reference_value,
                    "discounted_value": discounted_value,
                    "valuation_contribution": float(contribution),
                    "thin_last_trade": bool(thin_last_trade),
                    "security": security,
                }
            )

        positions_reference_value = float(positions_reference_value)
        positions_discounted_value = float(positions_discounted_value)
        partial_total = cash + positions_discounted_value
        if not math.isfinite(partial_total):
            raise ValueError("Invalid account valuation")
        asset_side_complete = not missing_prices
        total_reference_value: Optional[float] = (
            float(partial_total) if asset_side_complete else None
        )
        asset_side = {
            "cash": cash,
            "positions_reference_value": positions_reference_value,
            "positions_discounted_value": positions_discounted_value,
            "partial_total_reference_value": float(partial_total),
            "total_reference_value": total_reference_value,
            "complete": bool(asset_side_complete),
            "missing_prices": list(missing_prices),
            "zero_priced_symbols": list(zero_priced_symbols),
            "skipped_positions": list(skipped_positions),
            "thin_quote_symbols": list(thin_quote_symbols),
            "discount_factor": factor,
            "valuation_time": valuation_time,
            "method": (
                "cash + Σ(quantity × 最后成交价 × discount_factor)；最后成交价对该"
                "标的全量持仓生效。quantity=0 的创世记录可提供参考价，但不计入"
                "真实成交量或经济复苏。缺价时资产侧不完整，不计算 total。"
            ),
        }

        # Validate against the shared valuator and keep the canonical result
        # available for the existing settlement-rule reference below.
        shared_valuation = value_snapshot(snap, discount_factor=factor)

        # --- cash ledger and reconciliation ---------------------------------
        reconciliation = _ledger_reconciliation(
            conn,
            account_id=snap.account_id,
            snap=snap,
            cash=cash,
            ledger_limit=effective_ledger_limit,
        )
        recon_summary = reconciliation["summary"]
        if not recon_summary["cash_reconciled"]:
            warnings.append(
                {
                    "code": "unrecorded_cash",
                    "message": f"账面现金与 CASH 分录合计相差 "
                    f"{recon_summary['unrecorded_cash']:.6g}；通常为期初资金或直接写入，"
                    "不等同于利润。",
                }
            )
        if not recon_summary["equity_reconciled"]:
            warnings.append(
                {
                    "code": "unrecorded_equity",
                    "message": "部分持仓数量与 EQUITY 分录合计存在未入账差额；通常为期初"
                    "持仓或直接写入，不等同于利润。",
                }
            )

        cash_classification = {
            "cash_balance_is_profit": False,
            "borrowed_principal_is_real_cash": True,
            "borrowed_principal_is_profit": False,
            "income_statement_modeled": False,
            "profit_status": "unmodeled",
            "note": (
                "账面现金是可用于支付的余额存量。借入本金到账后是真实现金，"
                "但不是利润；当前程序没有收入/融资/本金分类，因此不能从 cash "
                "余额或分录正负号推断利润。"
            ),
        }

        # --- open orders -----------------------------------------------------
        open_orders = _open_orders(
            conn, account_id=snap.account_id, available_cash=available_cash
        )
        if open_orders.get("available") and open_orders.get("count"):
            warnings.append(
                {
                    "code": "open_orders_no_lock",
                    "message": f"存在 {open_orders['count']} 笔未成交挂单；当前撮合不冻结"
                    "现金/持仓，报告未扣减。",
                }
            )
        if open_orders.get("cash_exposure_exceeds_available_cash"):
            warnings.append(
                {
                    "code": "order_notional_exceeds_cash",
                    "message": "未成交 BUY 挂单名义金额合计超过可用现金；当前下单不锁资，"
                    "全部成交时可能因现金不足失败，报告只提示风险。",
                }
            )

        # --- obligations, guarantees and contracts ---------------------------
        contract_inventory = _contract_inventory(
            conn, snap.account_id, candidates=_contract_candidates
        )
        obligations = {
            "modeled": False,
            "status": "unknown",
            "payables": None,
            "receivables": None,
            "items": None,
            "reason": (
                "当前没有可唯一识别的义务记录（币种、到期日、已付/待付、义务人/"
                "权利人）。contracts.terms_json/rules 是通用可编程条款，无法静态"
                "求值；本报告不解析条款文字，也不靠正则猜测。"
            ),
            "note": (
                "到期应付/应收为 unknown，不是 0。附条件尚未成立的未来收入不能"
                "按面值计作现款；通用可编程条款无法静态求值时同样保持 unknown。"
            ),
            "contract_inventory": contract_inventory,
        }
        guarantees = {
            "modeled": False,
            "status": "unknown",
            "max_loss": None,
            "contingent_commitments": None,
            "collateral": None,
            "items": None,
            "reason": (
                "当前没有担保/抵押/质押/或有承诺记录（触发条件、覆盖范围、最大"
                "可能损失）。不从合约文本、市场挂单或持仓推断担保。"
            ),
            "double_counting_note": (
                "未建模，因此无法执行“同一担保不得同时计为现金流出与仍未发生"
                "的全额负债”的排重；后续若建模，应同时记录最大损失、触发条件"
                "和覆盖范围。"
            ),
        }

        # --- net worth / bankruptcy screen ----------------------------------
        missing_items: List[str] = [
            "matured_payables",
            "matured_receivables",
            "guarantees_and_contingent_commitments",
            "collateral_and_pledges",
            "account_reservations_and_frozen_amounts",
        ]
        missing_items.extend(f"missing_price:{symbol}" for symbol in missing_prices)
        net_worth = {
            "status": "unknown",
            "amount": None,
            "asset_side_complete": bool(asset_side_complete),
            "missing_items": list(missing_items),
            "missing_prices": list(missing_prices),
            "valuation_time": valuation_time,
            "method": (
                "净值 = 现金 + 持仓参考值 - 到期应付 + 到期应收 - 担保/或有承诺 - "
                "冻结/预留。当前只有资产侧可核对；负债、担保与冻结未建模，故不"
                "计算 amount，且不把未知项当作 0。"
            ),
            "note": (
                "通用可编程合约条款无法静态求值，不能把未知债务写成零；"
                "缺价时资产侧也不完整。"
            ),
        }

        # Reproduce (without writing) the existing victory.py asset-side rule
        # so callers can see exactly what the current program would do.
        current_status = str(snap.status).strip().upper()
        if missing_prices:
            existing_reference = {
                "evaluable": False,
                "would_refuse": True,
                "refusal_reason": "missing_prices",
                "would_status": None,
                "would_bankrupt": None,
                "would_change_status": None,
                "asset_side_total": None,
                "missing_prices": list(missing_prices),
                "note": (
                    "现有 update_player_settlement 在缺价时拒绝写库；报告不给出"
                    "出局结论。"
                ),
            }
        else:
            total = float(shared_valuation.total_value)
            if current_status == "SPECTATOR":
                would_status = "SPECTATOR"
            elif current_status == "BANKRUPT":
                would_status = (
                    "ACTIVE"
                    if total >= BANKRUPTCY_REVIVAL_THRESHOLD
                    else "BANKRUPT"
                )
            elif total <= BANKRUPTCY_THRESHOLD:
                would_status = "BANKRUPT"
            else:
                would_status = "ACTIVE"
            existing_reference = {
                "evaluable": True,
                "would_refuse": False,
                "refusal_reason": None,
                "would_status": would_status,
                "would_bankrupt": bool(would_status == "BANKRUPT"),
                "would_change_status": bool(would_status != current_status),
                "asset_side_total": total,
                "missing_prices": [],
                "note": (
                    "仅复算 victory.update_player_settlement 的现有资产侧规则；"
                    "它忽略未建模债务/担保/冻结，不代表完整偿付能力判断。"
                ),
            }

        screen_reasons = [
            "unmodeled_payables_receivables",
            "unmodeled_guarantees_and_contingent_commitments",
            "unmodeled_collateral_and_reservations",
        ]
        if missing_prices:
            screen_reasons.append("missing_prices")
        bankruptcy_screen = {
            "status": "indeterminate",
            "reasons": screen_reasons,
            "threshold": BANKRUPTCY_THRESHOLD,
            "revival_threshold": BANKRUPTCY_REVIVAL_THRESHOLD,
            "current_status": current_status,
            "existing_rule_reference": existing_reference,
            "note": (
                "本报告不改变 2720/3000 阈值，不写入 accounts.status 或 "
                "total_valuation，不判定出局。缺价时返回 unknown；"
                "无缺价时也只给出当前资产侧规则参考，未建模负债可能改变真实"
                "偿付能力。"
            ),
        }

        if not missing_prices:
            warnings.append(
                {
                    "code": "net_worth_unknown",
                    "message": "净值 unknown：资产侧可核对，但到期应付/应收、担保与冻结"
                    "未建模，不能把未知债务当零。",
                }
            )
        else:
            warnings.append(
                {
                    "code": "asset_side_incomplete",
                    "message": f"资产侧缺价：{', '.join(missing_prices)}；不据此判定出局。",
                }
            )

        report = {
            "report_version": REPORT_VERSION,
            "account_id": snap.account_id,
            "room_id": room_id,
            "valuation_time": valuation_time,
            "current_status": current_status,
            "stored_total_valuation": stored_total,
            "cash": {
                "balance": cash,
                "available": available_block,
                "classification": cash_classification,
            },
            "positions": positions_out,
            "asset_side": asset_side,
            "reconciliation": reconciliation,
            "open_orders": open_orders,
            "obligations": obligations,
            "guarantees": guarantees,
            "net_worth": net_worth,
            "bankruptcy_screen": bankruptcy_screen,
            "warnings": warnings,
            "missing_items": missing_items,
        }
        return report


def reconcile_account(
    account_id: str,
    *,
    discount_factor: float = 1.0,
    now: Optional[datetime] = None,
    ledger_limit: int = _DEFAULT_LEDGER_LIMIT,
) -> Dict[str, Any]:
    """Semantic alias for :func:`build_account_report`."""

    return build_account_report(
        account_id,
        discount_factor=discount_factor,
        now=now,
        ledger_limit=ledger_limit,
    )


__all__ = [
    "REPORT_VERSION",
    "RESERVATION_MODEL_AVAILABLE",
    "build_account_report",
    "reconcile_account",
]
