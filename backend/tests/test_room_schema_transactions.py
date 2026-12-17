"""Room schema lifecycle: transaction safety, lazy migration, cache and bookkeeping.

Design 23 section 1A.  Every test uses an isolated temporary SQLite room; the
production ``backend/data`` directory is never touched.
"""
from __future__ import annotations

import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.domain.events.envelope import EventEnvelopeJson  # noqa: E402
from ifrontier.infra.sqlite import attestations as attestation_db  # noqa: E402
from ifrontier.infra.sqlite import db as sqlite_db  # noqa: E402
from ifrontier.infra.sqlite import idempotency as idempotency_db  # noqa: E402
from ifrontier.infra.sqlite import news_evidence as evidence_db  # noqa: E402
from ifrontier.infra.sqlite import schema as schema_module  # noqa: E402
from ifrontier.infra.sqlite import world_facts as world_facts_db  # noqa: E402
from ifrontier.infra.sqlite.db import (  # noqa: E402
    close_connection,
    get_connection,
    room_id_var,
    transaction,
)
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot, spend_cash  # noqa: E402


# Minimal legacy room: only the shared tables that predate the attestation /
# news-evidence revisions plus a probe table owned by the test.
BASE_SCHEMA_SQL = """
CREATE TABLE accounts (
    account_id TEXT PRIMARY KEY,
    owner_type TEXT NOT NULL,
    caste_id TEXT,
    cash REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    total_valuation REAL NOT NULL DEFAULT 0
);
CREATE TABLE positions (
    account_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    quantity REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (account_id, symbol)
);
CREATE TABLE ledger_entries (
    entry_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    asset_type TEXT NOT NULL,
    symbol TEXT NOT NULL,
    delta REAL NOT NULL,
    event_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    correlation_id TEXT,
    causation_id TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    actor_json TEXT NOT NULL DEFAULT '{}',
    actor_user_id TEXT,
    actor_agent_id TEXT,
    contract_id TEXT
);
CREATE TABLE game_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE schema_probe (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    note TEXT NOT NULL
);
"""

ATTESTATION_TABLES = (
    "attestation_services",
    "attestation_quotes",
    "attestation_cases",
    "attestation_materials",
    "attestation_claims",
    "attestation_challenges",
    "attestation_reviews",
    "attestation_decisions",
    "attestation_adapter_calls",
    "attestation_bond_reservations",
    "attestation_payments",
)
EVIDENCE_TABLES = (
    "news_evidence_packs",
    "news_evidence_items",
    "news_evidence_declarations",
    "news_evidence_disclosures",
    "news_evidence_contract_bindings",
    "news_evidence_case_submissions",
)
WORLD_FACT_TABLES = (
    "world_fact_records",
    "world_fact_publications",
    "world_plot_candidates",
)
ATTESTATION_INDEXES = (
    "idx_attestation_cases_service_status",
    "idx_attestation_cases_status",
    "idx_attestation_materials_case",
    "idx_attestation_materials_request",
    "idx_attestation_claims_case",
    "idx_attestation_claims_root",
    "idx_attestation_claims_decision",
    "idx_attestation_claims_request",
    "idx_attestation_challenges_case",
    "idx_attestation_reviews_challenge",
    "idx_attestation_decisions_case",
    "idx_attestation_adapter_calls_case",
    "idx_attestation_bond_reservations_account",
    "idx_attestation_payments_case",
    "idx_attestation_cases_open",
    "idx_events_event_type",
)
EVIDENCE_INDEXES = (
    "idx_news_evidence_packs_owner",
    "idx_news_evidence_packs_case",
    "idx_news_evidence_packs_contract",
    "idx_news_evidence_items_pack",
    "idx_news_evidence_items_kind",
    "idx_news_evidence_items_group",
    "idx_news_evidence_declarations_by",
    "idx_news_evidence_disclosures_pack",
    "idx_news_evidence_disclosures_scope",
    "idx_news_evidence_bindings_contract",
    "idx_news_evidence_bindings_pack",
    "idx_news_evidence_submissions_case",
    "idx_news_evidence_submissions_pack",
    "idx_events_news_variant_id",
    "idx_events_news_card_id",
    "idx_events_news_delivery_id",
    "idx_events_news_new_variant_id",
    "idx_events_news_disclosure_id",
    "idx_events_settlement_event_key",
)
WORLD_FACT_INDEXES = (
    "world_fact_records_key_version",
    "world_fact_records_status",
    "world_fact_publications_key_time",
    "world_fact_publications_variant",
    "world_plot_candidates_outcome",
)
IDEMPOTENCY_INDEXES = ("idx_request_idempotency_created_at",)


class CallerFailure(RuntimeError):
    """Sentinel raised by the test after calling ensure_schema in a transaction."""


def _raw(conn):
    while not isinstance(conn, sqlite3.Connection) and hasattr(conn, "_conn"):
        conn = conn._conn
    return conn


def _objects(kind: str) -> set[str]:
    rows = _raw(get_connection()).execute(
        "SELECT name FROM sqlite_master WHERE type = ?", (kind,)
    ).fetchall()
    return {str(row[0]) for row in rows}


def _tables() -> set[str]:
    return _objects("table")


def _indexes() -> set[str]:
    return _objects("index")


def _count(table: str) -> int:
    row = get_connection().execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return int(row[0])


@contextmanager
def _use_room(room_id: str):
    token = room_id_var.set(room_id)
    try:
        yield
    finally:
        room_id_var.reset(token)


@contextmanager
def _sql_trace(conn):
    statements: list[str] = []
    raw = _raw(conn)
    raw.set_trace_callback(statements.append)
    try:
        yield statements
    finally:
        raw.set_trace_callback(None)


def _commit_count(statements: list[str]) -> int:
    return sum(1 for sql in statements if sql.strip().upper().startswith("COMMIT"))


def _schema_error():
    from ifrontier.infra.sqlite.schema_guard import SchemaNotInitializedError

    return SchemaNotInitializedError


@pytest.fixture
def room(tmp_path, monkeypatch):
    root = tmp_path / "rooms"
    root.mkdir()

    def _db_path(room_id: str) -> Path:
        room_dir = root / room_id
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    monkeypatch.setattr(sqlite_db, "_get_db_path", _db_path)
    room_id = f"schema-tx-{uuid4().hex[:10]}"
    token = room_id_var.set(room_id)
    try:
        yield room_id
    finally:
        close_all = getattr(sqlite_db, "close_room_connections", None)
        if close_all is not None:
            close_all(room_id)
        else:
            close_connection(room_id)
        room_id_var.reset(token)


def _seed_legacy_room() -> None:
    """Create only the pre-revision schema, then reconnect (fresh cache)."""
    close_connection(room_id_var.get())
    conn = get_connection()
    conn.executescript(BASE_SCHEMA_SQL)
    conn.commit()
    close_connection(room_id_var.get())
    get_connection()


def _seed_named_room(room_id: str, notes: tuple[str, ...] = ()) -> None:
    token = room_id_var.set(room_id)
    try:
        close_connection(room_id)
        conn = get_connection()
        conn.executescript(BASE_SCHEMA_SQL)
        for note in notes:
            conn.execute("INSERT INTO schema_probe(note) VALUES (?)", (note,))
        conn.commit()
        close_connection(room_id)
    finally:
        room_id_var.reset(token)


def _old_room_with_indexes_missing(module, indexes: tuple[str, ...]) -> None:
    """Create the target tables, drop migration indexes, then reconnect (cold cache)."""
    _seed_legacy_room()
    module.ensure_schema()
    raw = _raw(get_connection())
    for index in indexes:
        raw.execute(f"DROP INDEX IF EXISTS {index}")
    raw.commit()
    close_connection(room_id_var.get())
    get_connection()


def _insert_attestation_service(service_id: str) -> None:
    raw = _raw(get_connection())
    raw.execute(
        "INSERT INTO attestation_services(service_id, display_name, controller_id, "
        "bond_account, operating_account, created_at, updated_at) "
        "VALUES (?, ?, ?, 'bond', 'operating', '2026-01-01T00:00:00+00:00', "
        "'2026-01-01T00:00:00+00:00')",
        (service_id, "Old row", service_id),
    )
    raw.commit()


def _insert_evidence_declaration(declaration_id: str) -> None:
    raw = _raw(get_connection())
    raw.execute(
        "INSERT INTO news_evidence_declarations(declaration_id, declared_by, "
        "recorded_by, text, declared_at, digest, request_key, request_digest, created_at) "
        "VALUES (?, 'user:a', 'user:a', 'said X', '2026-01-01T00:00:00+00:00', 'd', "
        "'rk', 'rd', '2026-01-01T00:00:00+00:00')",
        (declaration_id,),
    )
    raw.commit()


# ---------------------------------------------------------------------------
# 1. Design 23 section 1A: first ensure_schema inside transaction()
# ---------------------------------------------------------------------------


def test_blank_control_probe_rolls_back(room):
    """Control: without ensure_schema the caller transaction rolls back cleanly."""
    _seed_legacy_room()
    try:
        with transaction() as conn:
            conn.execute("INSERT INTO schema_probe(note) VALUES ('control')")
            raise CallerFailure("rollback")
    except CallerFailure:
        pass
    assert _count("schema_probe") == 0
    assert "sqlite_master" not in _tables() or True


@pytest.mark.parametrize(
    "module, tables, first_index",
    [
        (attestation_db, ATTESTATION_TABLES, "idx_attestation_cases_open"),
        (evidence_db, EVIDENCE_TABLES, "idx_news_evidence_packs_owner"),
        (world_facts_db, WORLD_FACT_TABLES, "world_fact_records_key_version"),
        (idempotency_db, ("request_idempotency",), "idx_request_idempotency_created_at"),
    ],
    ids=["attestations", "news_evidence", "world_facts", "idempotency"],
)
def test_first_ensure_schema_inside_transaction_must_not_commit_caller(
    room, module, tables, first_index
):
    """Baseline: executescript implicitly commits the probe row (== 1).

    Fixed: ensure_schema refuses to create missing tables inside a caller
    transaction (SchemaNotInitializedError); the outer transaction still rolls
    back, leaves no probe row and no partially created schema.
    """
    _seed_legacy_room()
    assert not (set(tables) & _tables())

    error = None
    try:
        with transaction() as conn:
            conn.execute("INSERT INTO schema_probe(note) VALUES ('first')")
            try:
                module.ensure_schema()
            except Exception as exc:  # noqa: BLE001 - record what the store did
                error = exc
                raise
            raise CallerFailure("after ensure_schema")
    except Exception:
        pass

    probe_rows = _count("schema_probe")
    leaked_tables = sorted(set(tables) & _tables())
    assert error is not None, (
        "ensure_schema must refuse missing tables inside a transaction; "
        f"probe_rows={probe_rows} leaked_tables={leaked_tables}"
    )
    assert error.__class__.__name__ == "SchemaNotInitializedError"
    assert "transaction" in str(error).lower()
    assert "init_schema" in str(error) or "init_attestation_schema" in str(error) or "init_news_evidence_schema" in str(error)
    # Baseline committed the probe row and created the tables/indexes early.
    assert probe_rows == 0, f"outer transaction wrote probe row {probe_rows} before rollback"
    assert not leaked_tables, f"tables leaked from a rolled-back transaction: {leaked_tables}"
    assert first_index not in _indexes(), f"partial index leaked: {first_index}"


def test_economic_writes_inside_transaction_roll_back_when_schema_refuses(room):
    """Real ledger entry/account/event writes must not survive a refused schema."""
    _seed_legacy_room()
    create_account("user:alice", owner_type="user", initial_cash=1000.0)
    event = EventEnvelopeJson(
        event_id=uuid4(),
        event_type="news.card_created",
        occurred_at=datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc),
        payload={"card_id": "card-1"},
    )
    try:
        with transaction() as conn:
            spend_cash(account_id="user:alice", amount=100.0, event_id="evt-first")
            SqliteEventStore().append(event)
            attestation_db.ensure_schema()
            raise CallerFailure("after ensure_schema")
    except Exception as exc:  # noqa: BLE001
        assert exc.__class__.__name__ == "SchemaNotInitializedError"

    assert get_snapshot("user:alice").cash == pytest.approx(1000.0)
    assert _count("ledger_entries") == 0
    assert _count("events") == 0
    assert not (set(ATTESTATION_TABLES) & _tables())


@pytest.mark.parametrize(
    "module, tables, indexes",
    [
        (attestation_db, ATTESTATION_TABLES, ATTESTATION_INDEXES),
        (evidence_db, EVIDENCE_TABLES, EVIDENCE_INDEXES),
        (world_facts_db, WORLD_FACT_TABLES, WORLD_FACT_INDEXES),
        (idempotency_db, ("request_idempotency",), IDEMPOTENCY_INDEXES),
    ],
    ids=["attestations", "news_evidence", "world_facts", "idempotency"],
)
def test_refused_first_use_retries_same_connection_and_then_caches(
    room, module, tables, indexes
):
    _seed_legacy_room()
    error_type = _schema_error()
    with pytest.raises(error_type):
        with transaction() as conn:
            conn.execute("INSERT INTO schema_probe(note) VALUES ('retry')")
            module.ensure_schema()
    assert _count("schema_probe") == 0
    assert not (set(tables) & _tables())

    # Same connection, outside the transaction: the retry creates everything.
    module.ensure_schema()
    assert set(tables) <= _tables()
    assert set(indexes) <= _indexes(), sorted(set(indexes) - _indexes())
    assert module.tables_ready() is True
    assert module.schema_ready() is True

    # Positive cache is trusted only after sqlite_master confirmed everything:
    # a second call on this connection issues no SQL at all.
    with _sql_trace(get_connection()) as statements:
        module.ensure_schema()
    assert statements == []


@pytest.mark.parametrize(
    "module, tables, indexes",
    [
        (attestation_db, ATTESTATION_TABLES, ATTESTATION_INDEXES),
        (evidence_db, EVIDENCE_TABLES, EVIDENCE_INDEXES),
    ],
    ids=["attestations", "news_evidence"],
)
def test_refusal_leaves_caller_transaction_intact_for_commit(room, module, tables, indexes):
    """A refused ensure_schema must not poison or commit the caller transaction."""
    _seed_legacy_room()
    error_type = _schema_error()
    with transaction() as conn:
        conn.execute("INSERT INTO schema_probe(note) VALUES ('before-refusal')")
        with pytest.raises(error_type):
            module.ensure_schema()
        # The caller transaction is still open and usable.
        conn.execute("INSERT INTO schema_probe(note) VALUES ('after-refusal')")
    assert _count("schema_probe") == 2
    assert not (set(tables) & _tables())
    assert not (set(indexes) & _indexes())

    # It still builds normally once called outside the transaction.
    module.ensure_schema()
    assert set(tables) <= _tables()
    assert set(indexes) <= _indexes()
    assert _count("schema_probe") == 2


@pytest.mark.parametrize(
    "module, tables, first_index",
    [
        (attestation_db, ATTESTATION_TABLES, "idx_attestation_cases_open"),
        (evidence_db, EVIDENCE_TABLES, "idx_news_evidence_packs_owner"),
    ],
    ids=["attestations", "news_evidence"],
)
def test_refused_first_use_then_reconnect_builds_schema(
    room, module, tables, first_index
):
    _seed_legacy_room()
    error_type = _schema_error()
    with pytest.raises(error_type):
        with transaction() as conn:
            conn.execute("INSERT INTO schema_probe(note) VALUES ('reconnect')")
            module.ensure_schema()
    assert _count("schema_probe") == 0
    assert not (set(tables) & _tables())

    # A fresh connection (restart) with no positive cache still builds lazily.
    close_connection(room_id_var.get())
    get_connection()
    assert module.schema_ready() is False
    module.ensure_schema()
    assert set(tables) <= _tables()
    assert first_index in _indexes()
    assert module.schema_ready() is True
    assert _count("schema_probe") == 0


@pytest.mark.parametrize(
    "module, tables, indexes",
    [
        (
            attestation_db,
            ATTESTATION_TABLES,
            ("idx_attestation_cases_open", "idx_events_event_type", "idx_attestation_cases_status"),
        ),
        (
            evidence_db,
            EVIDENCE_TABLES,
            (
                "idx_events_news_variant_id",
                "idx_events_news_card_id",
                "idx_events_news_delivery_id",
                "idx_events_news_new_variant_id",
                "idx_events_news_disclosure_id",
                "idx_events_settlement_event_key",
                "idx_news_evidence_packs_owner",
            ),
        ),
        (world_facts_db, WORLD_FACT_TABLES, ("world_fact_records_key_version",)),
        (idempotency_db, ("request_idempotency",), IDEMPOTENCY_INDEXES),
    ],
    ids=["attestations", "news_evidence", "world_facts", "idempotency"],
)
def test_rolled_back_index_migration_is_not_cached_as_ready(
    room, module, tables, indexes
):
    _old_room_with_indexes_missing(module, indexes)
    assert not (set(indexes) & _indexes())
    assert module.schema_ready() is False

    with pytest.raises(CallerFailure):
        with transaction() as conn:
            conn.execute("INSERT INTO schema_probe(note) VALUES ('idx-rollback')")
            module.ensure_schema()
            # DDL is visible inside the caller transaction...
            assert set(indexes) <= _indexes()
            raise CallerFailure("rollback index migration")

    # ...but the outer rollback removes both the probe row and the new indexes.
    assert _count("schema_probe") == 0
    assert not (set(indexes) & _indexes())
    assert module.schema_ready() is False

    # The next call on the same connection must really re-create them (a false
    # ready-cache hit would leave the indexes absent here).
    with _sql_trace(get_connection()) as statements:
        module.ensure_schema()
    assert any("CREATE INDEX" in sql.upper() for sql in statements)
    assert set(indexes) <= _indexes(), sorted(set(indexes) - _indexes())
    assert module.schema_ready() is True
    with _sql_trace(get_connection()) as statements2:
        module.ensure_schema()
    assert statements2 == []


def test_old_room_missing_indexes_repaired_by_ensure_and_explicit_init(room):
    _seed_legacy_room()
    attestation_db.ensure_schema()
    _insert_attestation_service("svc-old")
    evidence_db.ensure_schema()
    _insert_evidence_declaration("decl-old")
    raw = _raw(get_connection())
    for index in ("idx_attestation_cases_open", "idx_attestation_cases_status", "idx_events_event_type"):
        raw.execute(f"DROP INDEX IF EXISTS {index}")
    for index in EVIDENCE_INDEXES:
        raw.execute(f"DROP INDEX IF EXISTS {index}")
    raw.commit()
    close_connection(room_id_var.get())
    get_connection()
    assert "idx_attestation_cases_open" not in _indexes()
    assert "idx_events_news_variant_id" not in _indexes()

    # Lazy outside-transaction migration repairs base + additive indexes and
    # keeps existing rows intact.
    attestation_db.ensure_schema()
    evidence_db.ensure_schema()
    assert "idx_attestation_cases_open" in _indexes()
    assert "idx_events_event_type" in _indexes()
    assert "idx_attestation_cases_status" in _indexes()
    assert set(EVIDENCE_INDEXES) <= _indexes()
    assert _count("attestation_services") == 1
    assert _count("news_evidence_declarations") == 1

    # Explicit migration repairs an old room even when the positive cache is
    # warm (force path bypasses the cache and verifies sqlite_master).
    raw = _raw(get_connection())
    raw.execute("DROP INDEX IF EXISTS idx_attestation_cases_open")
    raw.execute("DROP INDEX IF EXISTS idx_events_news_variant_id")
    raw.commit()
    assert "idx_attestation_cases_open" not in _indexes()
    attestation_db.init_attestation_schema()
    evidence_db.init_news_evidence_schema()
    assert "idx_attestation_cases_open" in _indexes()
    assert "idx_events_news_variant_id" in _indexes()
    assert _count("attestation_services") == 1
    assert _count("news_evidence_declarations") == 1


def test_init_schema_explicitly_builds_new_and_old_rooms_idempotently(room):
    _seed_legacy_room()
    raw = _raw(get_connection())
    raw.execute("INSERT INTO schema_probe(note) VALUES ('explicit')")
    raw.commit()

    schema_module.init_schema()
    assert set(ATTESTATION_TABLES) <= _tables()
    assert set(EVIDENCE_TABLES) <= _tables()
    assert set(WORLD_FACT_TABLES) <= _tables()
    assert "request_idempotency" in _tables()
    assert set(ATTESTATION_INDEXES) <= _indexes()
    assert set(EVIDENCE_INDEXES) <= _indexes()
    assert set(WORLD_FACT_INDEXES) <= _indexes()
    assert set(IDEMPOTENCY_INDEXES) <= _indexes()
    assert _count("schema_probe") == 1

    # A room initialised by init_schema is usable from inside a transaction
    # without any lazy creation: prebuilt tables/read paths do not refuse.
    with transaction():
        assert attestation_db.count_rows("attestation_services") == 0
        assert evidence_db.list_packs() == []
        assert world_facts_db.list_fact_records("missing") == []

    _insert_attestation_service("svc-explicit")
    _insert_evidence_declaration("decl-explicit")
    raw = _raw(get_connection())
    raw.execute(
        "INSERT INTO request_idempotency(actor, endpoint, request_key, request_hash, "
        "claim_token, state, created_at, claimed_at) VALUES "
        "('user:a', '/endpoint', 'key-1', 'hash', 'token', 'DONE', "
        "'2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
    )
    raw.commit()

    # Repeated init_schema is idempotent and preserves existing rows.
    schema_module.init_schema()
    assert _count("schema_probe") == 1
    assert _count("attestation_services") == 1
    assert _count("news_evidence_declarations") == 1
    assert _count("request_idempotency") == 1

    # Simulate an old room that also lacks new tables/indexes: explicit
    # init_schema repairs them even with the cache already warm.
    raw = _raw(get_connection())
    raw.execute("DROP TABLE attestation_payments")
    raw.execute("DROP TABLE news_evidence_contract_bindings")
    for index in ("idx_attestation_cases_open", "idx_events_event_type", "idx_events_news_variant_id"):
        raw.execute(f"DROP INDEX IF EXISTS {index}")
    raw.commit()
    assert "attestation_payments" not in _tables()
    assert "news_evidence_contract_bindings" not in _tables()

    schema_module.init_schema()
    assert "attestation_payments" in _tables()
    assert "news_evidence_contract_bindings" in _tables()
    assert "idx_attestation_cases_open" in _indexes()
    assert "idx_events_event_type" in _indexes()
    assert "idx_events_news_variant_id" in _indexes()
    assert _count("schema_probe") == 1
    assert _count("attestation_services") == 1
    assert _count("news_evidence_declarations") == 1
    assert _count("request_idempotency") == 1


def test_unmigrated_old_room_reads_do_not_create_schema_and_explicit_init_recovers(room):
    _seed_legacy_room()
    error_type = _schema_error()
    readers = (
        ("attestations", lambda: attestation_db.get_row("attestation_services", "service_id", "x")),
        ("news_evidence", lambda: evidence_db.list_packs()),
        ("world_facts", lambda: world_facts_db.get_latest_fact_record("missing")),
    )
    for label, reader in readers:
        assert getattr(
            {"attestations": attestation_db, "news_evidence": evidence_db, "world_facts": world_facts_db}[label],
            "schema_ready",
        )() is False
        with pytest.raises(error_type):
            reader()
        assert not (set(ATTESTATION_TABLES) & _tables())
        assert not (set(EVIDENCE_TABLES) & _tables())
        assert not (set(WORLD_FACT_TABLES) & _tables())

    # Read helpers inside a caller transaction also refuse without committing
    # the probe or leaking DDL.
    with pytest.raises(error_type):
        with transaction() as conn:
            conn.execute("INSERT INTO schema_probe(note) VALUES ('read-tx')")
            evidence_db.list_packs()
    assert _count("schema_probe") == 0
    assert not (set(EVIDENCE_TABLES) & _tables())

    # Read-only ensure is a pure sqlite_master probe and raises on old rooms.
    with pytest.raises(error_type) as excinfo:
        attestation_db.ensure_schema(readonly=True)
    assert "read-only" in str(excinfo.value).lower()
    assert not (set(ATTESTATION_TABLES) & _tables())
    assert idempotency_db.schema_ready() is False
    assert idempotency_db.peek(endpoint="/e", actor="user:a", request_key="k", payload={}) is None
    assert idempotency_db.count_records() == 0
    assert "request_idempotency" not in _tables()

    # Explicit migration (outside any read path) makes the old room usable.
    attestation_db.init_attestation_schema()
    evidence_db.init_news_evidence_schema()
    world_facts_db.init_world_facts_schema()
    idempotency_db.init_idempotency_schema()
    assert set(ATTESTATION_TABLES) <= _tables()
    assert set(EVIDENCE_TABLES) <= _tables()
    assert set(WORLD_FACT_TABLES) <= _tables()
    assert "request_idempotency" in _tables()
    assert set(ATTESTATION_INDEXES) <= _indexes()
    assert set(EVIDENCE_INDEXES) <= _indexes()
    assert attestation_db.get_row("attestation_services", "service_id", "x") is None
    assert evidence_db.list_packs() == []
    assert world_facts_db.get_latest_fact_record("missing") is None
    assert idempotency_db.peek(endpoint="/e", actor="user:a", request_key="k", payload={}) is None

    evidence_db.insert_declaration(
        {
            "declaration_id": "decl-after-init",
            "declared_by": "user:a",
            "recorded_by": "user:a",
            "text": "said Y",
            "declared_at": "2026-01-01T00:00:00+00:00",
            "digest": "d",
            "request_key": "rk-2",
            "request_digest": "rd",
            "created_at": "2026-01-01T00:00:00+00:00",
        }
    )
    assert evidence_db.get_declaration("decl-after-init")["text"] == "said Y"


def test_successful_transaction_with_index_migration_commits_exactly_once(room):
    _old_room_with_indexes_missing(attestation_db, ("idx_attestation_cases_open", "idx_events_event_type"))
    create_account("user:alice", owner_type="user", initial_cash=1000.0)
    event = EventEnvelopeJson(
        event_id=uuid4(),
        event_type="news.card_created",
        occurred_at=datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc),
        payload={"card_id": "card-commit"},
    )
    with _sql_trace(get_connection()) as statements:
        with transaction() as conn:
            spend_cash(account_id="user:alice", amount=100.0, event_id="evt-commit")
            SqliteEventStore().append(event)
            attestation_db.ensure_schema()
        # transaction() commits when the with-block exits (still traced).
    assert _commit_count(statements) == 1, statements
    assert not any(sql.strip().upper().startswith("ROLLBACK") for sql in statements)
    assert "idx_attestation_cases_open" in _indexes()
    assert "idx_events_event_type" in _indexes()
    assert get_snapshot("user:alice").cash == pytest.approx(900.0)
    assert _count("ledger_entries") == 1
    assert _count("events") == 1


@pytest.mark.parametrize(
    "module, tables, indexes",
    [
        (attestation_db, ATTESTATION_TABLES, ATTESTATION_INDEXES),
        (evidence_db, EVIDENCE_TABLES, EVIDENCE_INDEXES),
        (world_facts_db, WORLD_FACT_TABLES, WORLD_FACT_INDEXES),
        (idempotency_db, ("request_idempotency",), IDEMPOTENCY_INDEXES),
    ],
    ids=["attestations", "news_evidence", "world_facts", "idempotency"],
)
def test_failed_schema_creation_leaves_no_partial_ddl_and_retries(
    room, monkeypatch, module, tables, indexes
):
    _seed_legacy_room()
    original_statements = module._TABLE_STATEMENTS
    broken = original_statements + (
        "CREATE TABLE broken_after_valid (x INTEGER",
    )
    monkeypatch.setattr(module, "_TABLE_STATEMENTS", broken)
    with pytest.raises(sqlite3.Error):
        module.ensure_schema()
    assert not (set(tables) & _tables()), sorted(set(tables) & _tables())
    assert "broken_after_valid" not in _tables()
    assert not (set(indexes) & _indexes())
    assert module.schema_ready() is False

    # Same connection retry after the fault is repaired: no false cache, all
    # tables and indexes really exist.
    monkeypatch.setattr(module, "_TABLE_STATEMENTS", original_statements)
    module.ensure_schema()
    assert set(tables) <= _tables()
    assert set(indexes) <= _indexes()
    assert module.schema_ready() is True


def test_connection_cache_is_per_room_and_per_connection(room):
    room_b = f"{room}-b"
    _seed_legacy_room()
    attestation_db.ensure_schema()
    with _sql_trace(get_connection()) as warm_a:
        attestation_db.ensure_schema()
    assert warm_a == []

    with _use_room(room_b):
        _seed_legacy_room()
        assert attestation_db.schema_ready() is False
        error_type = _schema_error()
        with pytest.raises(error_type):
            with transaction() as conn:
                conn.execute("INSERT INTO schema_probe(note) VALUES ('room-b')")
                attestation_db.ensure_schema()
        assert _count("schema_probe") == 0
        assert not (set(ATTESTATION_TABLES) & _tables())
        attestation_db.ensure_schema()
        assert set(ATTESTATION_TABLES) <= _tables()
        assert not (set(EVIDENCE_TABLES) & _tables())
        close_connection(room_b)

    # Room A's connection/cache was not affected by room B.
    assert "news_evidence_packs" not in _tables()
    assert attestation_db.schema_ready() is True
    with _sql_trace(get_connection()) as warm_a_again:
        attestation_db.ensure_schema()
    assert warm_a_again == []
    assert _count("attestation_services") == 0


def test_close_room_connections_closes_worker_threads_and_reopens_fresh_db(room):
    room_b = f"{room}-other"
    close_room_all = sqlite_db.close_room_connections
    _seed_named_room(room, notes=("old-main",))
    _seed_named_room(room_b, notes=("other-room",))
    with _use_room(room_b):
        other_conn = get_connection()
        assert other_conn.execute("SELECT COUNT(*) FROM schema_probe").fetchone()[0] == 1

    with _use_room(room):
        main_conn = get_connection()
        assert get_connection() is main_conn  # per-thread reuse still works

        def worker_write(note: str):
            token = room_id_var.set(room)
            try:
                conn = get_connection()
                raw = _raw(conn)
                raw.execute("INSERT INTO schema_probe(note) VALUES (?)", (note,))
                raw.commit()
                notes = [r[0] for r in raw.execute("SELECT note FROM schema_probe ORDER BY id")]
                return id(conn), conn, notes
            finally:
                room_id_var.reset(token)

        def closed_probe(conn):
            try:
                conn.execute("SELECT 1")
                return "open"
            except sqlite3.ProgrammingError:
                return "closed"

        with ThreadPoolExecutor(max_workers=1) as pool:
            worker_conn_id, worker_conn, _ = pool.submit(worker_write, "old-worker").result(timeout=10)
            assert worker_conn is not main_conn

            with main_conn:
                main_conn.execute("INSERT INTO schema_probe(note) VALUES ('old-main-2')")
            notes = [r[0] for r in main_conn.execute("SELECT note FROM schema_probe ORDER BY id")]
            assert notes == ["old-main", "old-worker", "old-main-2"]

            # Stopping the room closes every thread's connection.
            closed = close_room_all(room)
            assert closed >= 2
            assert main_conn.closed is True
            assert worker_conn.closed is True
            with pytest.raises(sqlite3.ProgrammingError):
                main_conn.execute("SELECT 1")
            assert pool.submit(closed_probe, worker_conn).result(timeout=10) == "closed"

            # Another room is untouched.
            assert other_conn.execute("SELECT COUNT(*) FROM schema_probe").fetchone()[0] == 1
            with _use_room(room_b):
                assert get_connection() is other_conn

            # The old database file can be removed and replaced while both
            # threads are still alive (no leaked handle).
            db_path = Path(sqlite_db._get_db_path(room))
            for suffix in ("", "-wal", "-shm"):
                Path(str(db_path) + suffix).unlink(missing_ok=True)
            _seed_named_room(room, notes=("fresh",))

            # Reopening in the worker thread establishes a brand-new connection
            # to the new database, never the closed handle.
            new_worker_id, new_worker_conn, new_worker_notes = pool.submit(
                worker_write, "new-worker"
            ).result(timeout=10)
            assert new_worker_conn is not worker_conn
            assert new_worker_id != worker_conn_id
            assert new_worker_notes == ["fresh", "new-worker"]
            assert pool.submit(closed_probe, worker_conn).result(timeout=10) == "closed"

            with _use_room(room):
                new_main_conn = get_connection()
            assert new_main_conn is not main_conn
            assert new_main_conn.closed is False
            assert [r[0] for r in new_main_conn.execute("SELECT note FROM schema_probe ORDER BY id")] == [
                "fresh",
                "new-worker",
            ]
            assert close_room_all(room) >= 2
            assert new_main_conn.closed is True
            assert pool.submit(closed_probe, new_worker_conn).result(timeout=10) == "closed"

    close_room_all(room_b)


def test_close_connection_legacy_only_closes_current_thread_and_transactions_still_work(room):
    _seed_named_room(room, notes=("legacy",))

    def worker_open():
        token = room_id_var.set(room)
        try:
            conn = get_connection()
            with conn:
                conn.execute("INSERT INTO schema_probe(note) VALUES ('worker')")
            return conn
        finally:
            room_id_var.reset(token)

    with ThreadPoolExecutor(max_workers=1) as pool:
        worker_conn = pool.submit(worker_open).result(timeout=10)
        with _use_room(room):
            main_conn = get_connection()
            # Existing transaction reuse works unchanged.
            with pytest.raises(CallerFailure):
                with transaction() as tx:
                    tx.execute("INSERT INTO schema_probe(note) VALUES ('rollback-me')")
                    raise CallerFailure("rollback")
            assert _count("schema_probe") == 2
            with transaction() as tx:
                tx.execute("INSERT INTO schema_probe(note) VALUES ('committed')")
            assert _count("schema_probe") == 3

            close_connection(room)
            assert main_conn.closed is True
            assert worker_conn.closed is False  # legacy close is per-thread only
            assert pool.submit(lambda: worker_conn.execute("SELECT 1").fetchone()[0]).result(timeout=10) == 1

            # get_connection must not return the closed handle; the new handle
            # sees all committed rows and can write.
            new_main = get_connection()
            assert new_main is not main_conn
            assert new_main.closed is False
            with new_main:
                new_main.execute("INSERT INTO schema_probe(note) VALUES ('after-close')")
            assert [r[0] for r in new_main.execute("SELECT note FROM schema_probe ORDER BY id")] == [
                "legacy",
                "worker",
                "committed",
                "after-close",
            ]
            assert sqlite_db.close_room_connections(room) >= 2
            assert new_main.closed is True
            assert worker_conn.closed is True


# ---------------------------------------------------------------------------
# Malformed event payloads and the additive JSON expression indexes
# ---------------------------------------------------------------------------


NEWS_EVENT_INDEXES = (
    "idx_events_news_variant_id",
    "idx_events_news_card_id",
    "idx_events_news_delivery_id",
    "idx_events_news_new_variant_id",
    "idx_events_news_disclosure_id",
    "idx_events_settlement_event_key",
)


def _insert_raw_event(event_id: str, event_type: str, payload_json: str) -> None:
    raw = _raw(get_connection())
    raw.execute(
        "INSERT INTO events(event_id, event_type, occurred_at, payload_json, actor_json) "
        "VALUES (?, ?, '2026-12-17T09:00:00+00:00', ?, '{}')",
        (event_id, event_type, payload_json),
    )
    raw.commit()


def test_init_schema_json_indexes_allow_malformed_event_payloads_and_valid_reads(room):
    """Prebuilt expression indexes must not reject legacy/corrupt JSON rows."""
    schema_module.init_schema()
    assert set(NEWS_EVENT_INDEXES) <= _indexes()
    assert "idx_events_event_type" in _indexes()  # non-JSON event_type index unaffected
    assert _count("events") == 0

    # Malformed payloads must still be writable/updatable after init_schema
    # prebuilt the expression indexes (design 23 §1A follow-up regression).
    _insert_raw_event("e-malformed", "EventType.CONTRACT_RULE_EXECUTED", "not-json{")
    raw = _raw(get_connection())
    raw.execute(
        "UPDATE events SET payload_json = ? WHERE event_id = ?",
        ("still-not-json[", "e-malformed"),
    )
    raw.commit()
    assert _count("events") == 1

    # A normal JSON news event is indexed/readable alongside the corrupt row.
    _insert_raw_event(
        "e-valid",
        "news.broadcasted",
        '{"variant_id": "v1", "card_id": "c1", "delivery_id": "d1"}',
    )
    assert _count("events") == 2
    row = raw.execute(
        "SELECT json_extract(payload_json, '$.variant_id') AS variant_id "
        "FROM events WHERE event_type = 'news.broadcasted'"
    ).fetchone()
    assert row["variant_id"] == "v1"
    # The partial index excludes the malformed row; the read path can still
    # ask for JSON values on valid rows explicitly.
    valid_ids = [
        r["event_id"]
        for r in raw.execute(
            "SELECT event_id FROM events WHERE json_valid(payload_json) "
            "AND json_extract(payload_json, '$.card_id') = 'c1'"
        ).fetchall()
    ]
    assert valid_ids == ["e-valid"]


def test_old_room_with_malformed_event_rows_migrates_json_indexes_safely(room):
    """ensure_schema/init_schema over one old room that already has corrupt rows."""
    _seed_legacy_room()
    _insert_raw_event("e-bad-1", "EventType.CONTRACT_RULE_EXECUTED", "not-json{")
    _insert_raw_event("e-valid-1", "news.delivered", '{"delivery_id": "d1"}')
    _insert_raw_event("e-bad-2", "EventType.CONTRACT_RULE_EXECUTED", "[1, 2]")
    assert _count("events") == 3
    assert not (set(NEWS_EVENT_INDEXES) & _indexes())

    # Lazy old-room migration: creating the partial indexes over existing
    # malformed rows must succeed and keep all rows.
    evidence_db.ensure_schema()
    assert set(NEWS_EVENT_INDEXES) <= _indexes()
    assert _count("events") == 3
    assert evidence_db.schema_ready() is True

    # Old room with news tables but missing the additive event indexes (and a
    # new corrupt row inserted while the indexes were absent): explicit
    # init_schema() force-repairs them without failing on the corrupt rows.
    raw = _raw(get_connection())
    for index in NEWS_EVENT_INDEXES:
        raw.execute(f"DROP INDEX IF EXISTS {index}")
    raw.commit()
    assert not (set(NEWS_EVENT_INDEXES) & _indexes())
    _insert_raw_event("e-bad-3", "EventType.CONTRACT_RULE_EXECUTED", "not-json{")
    schema_module.init_schema()
    assert set(NEWS_EVENT_INDEXES) <= _indexes()
    assert "idx_events_event_type" in _indexes()
    assert _count("events") == 4
    assert [r["event_id"] for r in raw.execute(
        "SELECT event_id FROM events WHERE json_valid(payload_json) "
        "AND json_extract(payload_json, '$.delivery_id') = 'd1'"
    ).fetchall()] == ["e-valid-1"]

    # Per-module explicit migration follows the same safe path.
    for index in NEWS_EVENT_INDEXES:
        raw.execute(f"DROP INDEX IF EXISTS {index}")
    raw.commit()
    evidence_db.init_news_evidence_schema()
    assert set(NEWS_EVENT_INDEXES) <= _indexes()
    assert _count("events") == 4
    assert _count("news_evidence_packs") == 0
