"""Room-local operating history, trusted fact evidence and approved disclosures.

Trading halts do not imply insolvency. ``company_history`` is the state
projection read by scenario conditions; ``company_facts`` stores the internal
evidence record with both logical occurrence time and technical recording time;
``company_disclosures`` stores approved public projections.  Facts and public
disclosures are deliberately separate: a fact never becomes public merely
because it was written, and today's facts never rewrite yesterday's public
projection.

Company identity is currently bound one-to-one with a security symbol
(``issuer:<SYMBOL>``).  That prototype convention is not expanded into an
eternal company ID: a symbol that already exited stays exited and cannot be
reopened by reusing the same code.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

from ifrontier.infra.sqlite.db import (
    get_connection,
    is_transaction_active,
    savepoint,
    transaction,
)

STATES = {"OPERATING", "DISTRESSED", "DEFAULTED", "RESTRUCTURING", "LIQUIDATING", "EXITED"}

# Legal operating-state transitions.  EXITED is terminal.  Same-state entries
# are confirmations backed by new evidence: they do not need a new state row,
# but legacy ``record_state`` keeps appending them for backwards compatibility.
# No automatic rescue, automatic liquidation or automatic free funding exists:
# every transition requires an explicit trusted fact (or an explicit legacy
# state write in tests).
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "OPERATING": frozenset({"OPERATING", "DISTRESSED", "DEFAULTED", "RESTRUCTURING", "LIQUIDATING", "EXITED"}),
    "DISTRESSED": frozenset({"OPERATING", "DISTRESSED", "DEFAULTED", "RESTRUCTURING", "LIQUIDATING", "EXITED"}),
    "DEFAULTED": frozenset({"DEFAULTED", "RESTRUCTURING", "LIQUIDATING", "EXITED"}),
    "RESTRUCTURING": frozenset({"OPERATING", "DISTRESSED", "DEFAULTED", "RESTRUCTURING", "LIQUIDATING", "EXITED"}),
    "LIQUIDATING": frozenset({"LIQUIDATING", "EXITED"}),
    "EXITED": frozenset(),
}

FACT_OUTCOME_APPLIED = "APPLIED"
FACT_OUTCOME_CONFIRMED = "CONFIRMED"
FACT_OUTCOME_LATE = "LATE"
FACT_OUTCOMES = frozenset({FACT_OUTCOME_APPLIED, FACT_OUTCOME_CONFIRMED, FACT_OUTCOME_LATE})


class CompanyStateError(ValueError):
    """Base class for rejected company state/fact writes."""


class CompanyEventConflictError(CompanyStateError):
    """The same business event ID was replayed with different semantics."""


class LateCompanyEventError(CompanyStateError):
    """A late fact cannot replace a state that already occurred later."""


class InvalidCompanyTransitionError(CompanyStateError):
    """The requested state transition is not part of the operating model."""


class CompanyAlreadyExitedError(CompanyStateError):
    """An issuer that has exited cannot be reopened by a new event."""


class CompanyNotFoundError(CompanyStateError):
    """The symbol has no registered issuer history."""


def parse_company_time(value: object) -> datetime | None:
    """Parse stored/legacy timestamps as UTC.  Naive legacy values are UTC.

    New writes always store timezone-aware UTC ISO strings.  SQLite's
    ``CURRENT_TIMESTAMP`` (used by the listing trigger) and older rows may use
    ``YYYY-MM-DD HH:MM:SS``; both formats are accepted for reading.
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _require_aware_utc(value: datetime, *, name: str = "now") -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise CompanyStateError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


@contextmanager
def _company_write() -> Iterator[sqlite3.Connection]:
    """Run a company write atomically, or under a savepoint in an outer transaction."""
    conn = get_connection()
    if is_transaction_active():
        with savepoint(conn):
            yield conn
    else:
        with transaction() as tx:
            yield tx


def acquire_company_write_lock(conn: sqlite3.Connection, symbol: str) -> None:
    """First statement of a company write transaction: acquire the SQLite writer.

    A deferred transaction that reads before writing can later fail with a stale
    snapshot.  A no-op update of the symbol's history row takes the write lock
    first so every subsequent read observes the latest committed state.
    """
    conn.execute("UPDATE company_history SET seq = seq WHERE symbol = ?", (symbol,))


def init_company_schema() -> None:
    conn = get_connection()
    with conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS company_history (
                seq INTEGER PRIMARY KEY,
                event_id TEXT UNIQUE NOT NULL,
                company_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                state TEXT NOT NULL,
                reason TEXT NOT NULL,
                occurred_at TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS company_symbol_seq ON company_history(symbol, seq)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS company_facts (
                event_id TEXT PRIMARY KEY,
                source_type TEXT NOT NULL,
                company_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                state TEXT NOT NULL,
                reason TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                evidence_json TEXT NOT NULL DEFAULT '{}',
                outcome TEXT NOT NULL CHECK (outcome IN ('APPLIED', 'CONFIRMED', 'LATE')),
                state_seq INTEGER
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS company_facts_symbol_time "
            "ON company_facts(symbol, occurred_at, recorded_at)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS company_disclosures (
                disclosure_id TEXT PRIMARY KEY,
                event_id TEXT NOT NULL UNIQUE,
                symbol TEXT NOT NULL,
                state TEXT NOT NULL,
                reason TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                disclosed_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                approved_by TEXT NOT NULL,
                FOREIGN KEY(event_id) REFERENCES company_facts(event_id)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS company_disclosures_symbol_time "
            "ON company_disclosures(symbol, disclosed_at, occurred_at)"
        )
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS register_issuer AFTER INSERT ON securities
            BEGIN
                INSERT OR IGNORE INTO company_history(event_id, company_id, symbol, state, reason, occurred_at)
                VALUES ('listing:' || NEW.symbol, 'issuer:' || NEW.symbol, NEW.symbol,
                        'OPERATING', 'Initial listing', CURRENT_TIMESTAMP);
            END
        """)
        # Pool reloads and legacy trading-status edits cannot reopen an exited issuer.
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS preserve_issuer_exit AFTER UPDATE OF status ON securities
            WHEN NEW.status != 'HALTED' AND EXISTS (
                SELECT 1 FROM company_history WHERE symbol=NEW.symbol AND state='EXITED'
            )
            BEGIN
                UPDATE securities SET status='HALTED' WHERE symbol=NEW.symbol;
            END
        """)
        # Re-listing / re-inserting a previously exited symbol code cannot reopen trading.
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS preserve_issuer_exit_on_insert AFTER INSERT ON securities
            WHEN EXISTS (
                SELECT 1 FROM company_history WHERE symbol=NEW.symbol AND state='EXITED'
            )
            BEGIN
                UPDATE securities SET status='HALTED' WHERE symbol=NEW.symbol;
            END
        """)
        conn.execute("""
            INSERT OR IGNORE INTO company_history(event_id, company_id, symbol, state, reason, occurred_at)
            SELECT 'listing:' || symbol, 'issuer:' || symbol, symbol, 'OPERATING',
                   'Initial listing', CURRENT_TIMESTAMP FROM securities
        """)
        # Repair any pre-existing drift from an older database where an exited
        # issuer's trading status was still TRADABLE.  This also makes a
        # restart/pool reload converge to "exited implies halted".
        conn.execute("""
            UPDATE securities SET status='HALTED'
            WHERE status != 'HALTED' AND EXISTS (
                SELECT 1 FROM company_history
                WHERE company_history.symbol = securities.symbol
                  AND company_history.state = 'EXITED'
            )
        """)


def current_company(symbol: str) -> dict | None:
    row = get_connection().execute(
        "SELECT * FROM company_history WHERE symbol=? ORDER BY seq DESC LIMIT 1",
        (symbol.strip().upper(),),
    ).fetchone()
    return dict(row) if row else None


def _state_occurred_at(row: dict | sqlite3.Row | None) -> datetime | None:
    """Logical time of a state row; synthetic listing baselines have no logical time."""
    if row is None:
        return None
    if str(row["event_id"]).startswith("listing:"):
        return None
    return parse_company_time(row["occurred_at"])


def current_state_occurred_at(symbol: str) -> datetime | None:
    return _state_occurred_at(current_company(symbol))


def get_company_history_event(event_id: str) -> dict | None:
    row = get_connection().execute(
        "SELECT * FROM company_history WHERE event_id=?", (event_id,)
    ).fetchone()
    return dict(row) if row else None


def list_company_history(symbol: str) -> list[dict]:
    rows = get_connection().execute(
        "SELECT * FROM company_history WHERE symbol=? ORDER BY seq ASC",
        (symbol.strip().upper(),),
    ).fetchall()
    return [dict(row) for row in rows]


def _same_legacy_event(
    prior: dict | sqlite3.Row,
    *,
    symbol: str,
    state: str,
    reason: str,
    occurred_at: datetime,
) -> bool:
    prior_at = parse_company_time(prior["occurred_at"])
    return (
        str(prior["symbol"]) == symbol
        and str(prior["state"]) == state
        and str(prior["reason"]) == reason
        and prior_at is not None
        and prior_at == occurred_at
    )


def record_state(*, symbol: str, state: str, event_id: str, reason: str, now: datetime) -> bool:
    """Apply a legacy/untrusted-source-free state event once.

    This lower-level writer is kept for existing callers/tests and is used by
    the trusted fact adapter only after its evidence checks pass.  Production
    callers must use ``ifrontier.services.company_facts.record_company_fact``;
    news text, trade direction, player default and LLM guesses are not allowed
    to call this function as a fact source.

    Invariants: same ``event_id`` replays once; same ID with different
    semantics is rejected; late events do not replace newer states; EXITED is
    terminal; history is append-only.
    """
    symbol = str(symbol or "").strip().upper()
    event_id = str(event_id or "").strip()
    reason = str(reason or "")
    if state not in STATES or not event_id or not reason.strip():
        raise ValueError("invalid company event")
    if event_id.startswith("listing:"):
        raise ValueError("reserved company event id")
    occurred_at = _require_aware_utc(now, name="now")
    occurred_iso = occurred_at.isoformat()

    with _company_write() as conn:
        acquire_company_write_lock(conn, symbol)

        prior = conn.execute(
            "SELECT * FROM company_history WHERE event_id=?", (event_id,)
        ).fetchone()
        if prior is not None:
            if _same_legacy_event(
                prior, symbol=symbol, state=state, reason=reason, occurred_at=occurred_at
            ):
                return False
            raise CompanyEventConflictError("conflicting company event")
        # Confirmed/late facts have no history row of their own; a legacy write
        # must still not reuse their event ID with different semantics.
        has_facts_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='company_facts'"
        ).fetchone()
        if has_facts_table is not None and conn.execute(
            "SELECT 1 FROM company_facts WHERE event_id=?", (event_id,)
        ).fetchone() is not None:
            raise CompanyEventConflictError(
                "event_id is already used by a trusted company fact"
            )

        current = conn.execute(
            "SELECT * FROM company_history WHERE symbol=? ORDER BY seq DESC LIMIT 1",
            (symbol,),
        ).fetchone()
        if current is None:
            raise CompanyNotFoundError("unknown company")
        current_state = str(current["state"])
        if current_state == "EXITED":
            raise CompanyAlreadyExitedError("company already exited")
        current_at = _state_occurred_at(current)
        if current_at is not None and occurred_at < current_at:
            raise LateCompanyEventError("late company event cannot replace a newer state")
        if state not in ALLOWED_TRANSITIONS.get(current_state, frozenset()):
            raise InvalidCompanyTransitionError(
                f"transition {current_state} -> {state} is not allowed"
            )

        conn.execute(
            "INSERT INTO company_history(event_id, company_id, symbol, state, reason, occurred_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (event_id, current["company_id"], symbol, state, reason, occurred_iso),
        )
        if state == "EXITED":
            conn.execute("UPDATE securities SET status='HALTED' WHERE symbol=?", (symbol,))
        return True


def is_issuer_exited(symbol: str) -> bool:
    company = current_company(symbol)
    return bool(company and company["state"] == "EXITED")


def assert_issuer_not_exited(symbol: str) -> None:
    """Guard for trading-status writers (e.g. securities.set_status).

    The database trigger remains a backstop, but a silent trigger correction
    lets an HTTP API return success for a request that was actually denied.
    Callers that change ``securities.status`` should call this first and let
    the raised ValueError become an explicit client error.
    """
    if is_issuer_exited(symbol):
        raise CompanyAlreadyExitedError("issuer exited; symbol is permanently halted")


# --- Internal fact evidence (trusted adapter writes; never public directly) ---


def get_company_fact(event_id: str) -> dict | None:
    row = get_connection().execute(
        "SELECT * FROM company_facts WHERE event_id=?", (str(event_id),)
    ).fetchone()
    return dict(row) if row else None


def list_company_fact_rows(symbol: str) -> list[dict]:
    rows = get_connection().execute(
        "SELECT *, rowid AS fact_rowid FROM company_facts WHERE symbol=? "
        "ORDER BY occurred_at ASC, recorded_at ASC, rowid ASC",
        (symbol.strip().upper(),),
    ).fetchall()
    return [dict(row) for row in rows]


def insert_company_fact_row(
    *,
    event_id: str,
    source_type: str,
    company_id: str,
    symbol: str,
    state: str,
    reason: str,
    occurred_at: str,
    recorded_at: str,
    evidence_json: str,
    outcome: str,
    state_seq: int | None,
) -> None:
    conn = get_connection()
    with conn:
        conn.execute(
            """
            INSERT INTO company_facts(
                event_id, source_type, company_id, symbol, state, reason,
                occurred_at, recorded_at, evidence_json, outcome, state_seq
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                source_type,
                company_id,
                symbol,
                state,
                reason,
                occurred_at,
                recorded_at,
                evidence_json,
                outcome,
                state_seq,
            ),
        )


def list_undisclosed_company_fact_rows(symbol: str) -> list[dict]:
    rows = get_connection().execute(
        """
        SELECT f.*, f.rowid AS fact_rowid FROM company_facts AS f
        LEFT JOIN company_disclosures AS d ON d.event_id = f.event_id
        WHERE f.symbol = ? AND d.disclosure_id IS NULL
        ORDER BY f.occurred_at ASC, f.recorded_at ASC, f.rowid ASC
        """,
        (symbol.strip().upper(),),
    ).fetchall()
    return [dict(row) for row in rows]


# --- Approved public disclosure projections (external publication not wired) ---


def get_company_disclosure(event_id: str) -> dict | None:
    row = get_connection().execute(
        "SELECT * FROM company_disclosures WHERE event_id=?", (str(event_id),)
    ).fetchone()
    return dict(row) if row else None


def list_company_disclosure_rows(symbol: str) -> list[dict]:
    rows = get_connection().execute(
        "SELECT *, rowid AS disclosure_rowid FROM company_disclosures WHERE symbol=? "
        "ORDER BY disclosed_at ASC, occurred_at ASC, rowid ASC",
        (symbol.strip().upper(),),
    ).fetchall()
    return [dict(row) for row in rows]


def list_all_company_disclosure_rows() -> list[dict]:
    rows = get_connection().execute(
        "SELECT *, rowid AS disclosure_rowid FROM company_disclosures "
        "ORDER BY disclosed_at ASC, occurred_at ASC, rowid ASC"
    ).fetchall()
    return [dict(row) for row in rows]


def insert_company_disclosure_row(
    *,
    disclosure_id: str,
    event_id: str,
    symbol: str,
    state: str,
    reason: str,
    occurred_at: str,
    disclosed_at: str,
    recorded_at: str,
    approved_by: str,
) -> None:
    conn = get_connection()
    with conn:
        conn.execute(
            """
            INSERT INTO company_disclosures(
                disclosure_id, event_id, symbol, state, reason,
                occurred_at, disclosed_at, recorded_at, approved_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                disclosure_id,
                event_id,
                symbol,
                state,
                reason,
                occurred_at,
                disclosed_at,
                recorded_at,
                approved_by,
            ),
        )
