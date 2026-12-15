"""Room-local operating history. Trading halts do not imply insolvency."""
from __future__ import annotations

from datetime import datetime, timezone

from ifrontier.infra.sqlite.db import get_connection

STATES = {"OPERATING", "DISTRESSED", "DEFAULTED", "RESTRUCTURING", "LIQUIDATING", "EXITED"}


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
        conn.execute("""
            INSERT OR IGNORE INTO company_history(event_id, company_id, symbol, state, reason, occurred_at)
            SELECT 'listing:' || symbol, 'issuer:' || symbol, symbol, 'OPERATING',
                   'Initial listing', CURRENT_TIMESTAMP FROM securities
        """)


def current_company(symbol: str) -> dict | None:
    row = get_connection().execute(
        "SELECT * FROM company_history WHERE symbol=? ORDER BY seq DESC LIMIT 1",
        (symbol.strip().upper(),),
    ).fetchone()
    return dict(row) if row else None


def record_state(*, symbol: str, state: str, event_id: str, reason: str, now: datetime) -> bool:
    """Apply a confirmed event once, never infer a default from a rumour or quote."""
    symbol = symbol.strip().upper()
    if state not in STATES or not event_id.strip() or not reason.strip() or now.tzinfo is None:
        raise ValueError("invalid company event")
    conn = get_connection()
    with conn:
        # A single conditional insert serializes competing changes at the SQLite writer.
        result = conn.execute("""
            INSERT INTO company_history(event_id, company_id, symbol, state, reason, occurred_at)
            SELECT ?, company_id, symbol, ?, ?, ? FROM company_history
            WHERE seq=(SELECT MAX(seq) FROM company_history WHERE symbol=?)
              AND state != 'EXITED'
            ON CONFLICT(event_id) DO NOTHING
        """, (event_id, state, reason, now.astimezone(timezone.utc).isoformat(), symbol))
        if not result.rowcount:
            prior = conn.execute(
                "SELECT symbol,state,reason FROM company_history WHERE event_id=?", (event_id,)
            ).fetchone()
            if prior and tuple(prior) == (symbol, state, reason):
                return False
            raise ValueError("unknown or exited company, or conflicting company event")
        if state == "EXITED":
            conn.execute("UPDATE securities SET status='HALTED' WHERE symbol=?", (symbol,))
        return True
