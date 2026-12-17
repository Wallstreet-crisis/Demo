"""Repeatable local benchmark for the P7 "information economy" read/write paths.

The earlier ``bench_economic_explain.py`` covers the *economic explanation*
queries.  This tool measures the newer information-economy capabilities that
were added on top of the same SQLite room:

1. attestation scheduling: idle ticks, ticks with a few due reports, all-due
   ticks, repeated ticks (idempotence), periodic adapter calls and list reads;
2. contracts that reference one attestation result (N contracts -> one
   case/claim): activation validation, a full ``run_rules`` round, pinned vs
   following-correction bindings and old ``as_of`` views;
3. credit history: public / authorised / operator / paginated reads over a room
   with many statements, challenges, services, contracts and disclosures;
4. news evidence: pack build/trace, reference, holdings search, owner search,
   case submission and disclosure over a large news/event history;
5. fact verification: every fact type plus ``investigate`` with zero adapter
   calls and a read-only fingerprint;
6. world facts and a static structure review of the P7 modules.

Method (same spirit as ``bench_economic_explain.py``)
-----------------------------------------------------
* Every benchmark room is an **isolated SQLite room** under ``--out/rooms`` and
  is created through the **real** services with the offline deterministic
  adapter.  The real ``backend/data`` room and any player database are never
  touched; no model or network is used.
* Fixtures are schema-isomorphic histories: cases, contracts, claims, events,
  ledger entries, news rows and disclosures are created by real service calls
  in the same shapes the production code produces.  The report records the
  row counts of every table so the scale is explicit.
* Wall time: one instrumented run (SQL trace + rows + query-plan estimate +
  memory) plus plain repeats for read-only operations; mutating operations are
  measured by exactly one instrumented run and labelled ``wall_i`` so readers
  know instrumentation was active.  Median/min/max are reported for repeated
  reads.
* SQL: all statements and SELECTs are counted with
  ``sqlite3.Connection.set_trace_callback``.
* rows fetched: rows returned to Python through an instrumented connection
  proxy.  rows examined (``*``): ``EXPLAIN QUERY PLAN`` of each distinct SELECT
  shape; a full table ``SCAN`` without an index is charged that table's row
  count, otherwise the fetched row count.  Plan shapes are cached per SQL text
  (the estimate is labelled an estimate; it is not a SQLite internal counter).
* Memory: peak process working set sampled every ~10 ms, or ``tracemalloc``
  with ``--tracemalloc`` (slower; use for targeted checks).
* Read-only proofs: a state summary (table counts, case status distribution and
  cash snapshots) is compared before/after read workloads.  Idempotent tick
  checks compare the report, claim count and adapter-call count across repeats.

Usage
-----
    $env:PYTHONPATH='E:\\GitClone\\Demo\\pytest-tmp-check\\shim;E:\\GitClone\\Demo\\backend\\src'
    $env:PYTHONDONTWRITEBYTECODE='1'
    E:\\CondaEnvs\\ifrontier\\python.exe backend\\tools\\bench_information_economy.py `
        --out pytest-tmp-check\\perf-bench\\round11\\baseline

``--only`` restricts sections (``attestation,contract_refs,credit,news_evidence,fact_verification,world_facts,structure``);
``--scales`` sets the main scale list (default ``100,500,1000`` for attestation
and ``50,200,500`` for the reference/credit/news/fact rooms).  The script never
modifies production code or the real data directory.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import hashlib
import importlib
import json
import os
import platform
import re
import sqlite3
import statistics
import sys
import threading
import time
import tracemalloc
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from uuid import NAMESPACE_URL, uuid4, uuid5

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# --- ifrontier imports (all real; no mocks of the measured code) ------------
from ifrontier.app import room_meta as room_meta_module  # noqa: E402
from ifrontier.infra.sqlite import db as sqlite_db  # noqa: E402
from ifrontier.infra.sqlite import news as news_db  # noqa: E402
from ifrontier.infra.sqlite import news_evidence as news_evidence_db  # noqa: E402
from ifrontier.infra.sqlite import schema as schema_module  # noqa: E402
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var  # noqa: E402
from ifrontier.infra.sqlite.event_store import SqliteEventStore  # noqa: E402
from ifrontier.infra.sqlite.ledger import create_account, get_snapshot  # noqa: E402
from ifrontier.services import rights as rights_service  # noqa: E402
from ifrontier.services import attestation_reference as attestation_reference  # noqa: E402
from ifrontier.services.attestation_registry import AttestationRegistry  # noqa: E402
from ifrontier.services.attestation_services import AttestationService  # noqa: E402
from ifrontier.services.contracts import ContractService  # noqa: E402
from ifrontier.services.credit_history import CreditHistoryService  # noqa: E402
from ifrontier.services.fact_verification import investigate, verify_fact  # noqa: E402
from ifrontier.services.fact_verification import (  # noqa: E402
    verify_account_payment,
    verify_asset_transfer,
    verify_company_registration,
    verify_contract_execution,
    verify_news_publication,
    verify_right_usage,
    verify_right_validity,
    verify_statement_issued,
    verify_world_event,
)
from ifrontier.services.company_facts import approve_company_disclosure, record_company_fact  # noqa: E402
from ifrontier.services.news import NewsService  # noqa: E402
from ifrontier.services.news_evidence import NewsEvidenceService  # noqa: E402
from ifrontier.services.world_facts import (  # noqa: E402
    WorldFactsService,
    record_fact as world_record_fact,
)

# --- constants --------------------------------------------------------------
T0 = "2026-12-17T09:00:00+00:00"
T1 = "2026-12-17T10:00:00+00:00"
T1_30 = "2026-12-17T10:30:00+00:00"
T1_31 = "2026-12-17T10:31:00+00:00"
T1_32 = "2026-12-17T10:32:00+00:00"
T1_35 = "2026-12-17T10:35:00+00:00"
T1_40 = "2026-12-17T10:40:00+00:00"
T1_45 = "2026-12-17T10:45:00+00:00"
T2 = "2026-12-17T11:00:00+00:00"
T2_5 = "2026-12-17T11:05:00+00:00"
T2_10 = "2026-12-17T11:10:00+00:00"
T2_30 = "2026-12-17T11:30:00+00:00"
T3 = "2026-12-17T12:00:00+00:00"
T4 = "2026-12-17T13:00:00+00:00"
T5 = "2026-12-17T14:00:00+00:00"
T6 = "2026-12-17T15:00:00+00:00"
T7 = "2026-12-17T16:00:00+00:00"

SERVICE_ID = "registry:default"
OPERATOR_ID = "registry:default"
CLIENT_ID = "user:client"
SUBJECT_ID = "user:subject"
PROTOCOL = "attest-v1"

_ENV_KEYS = (
    "IF_AUTH_REQUIRED",
    "IF_GAME_TIME_ENABLED",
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
    "IF_GAME_NOW_UTC",
)

_PRELOAD = (
    "ifrontier.services.attestation_adapters",
    "ifrontier.services.attestation_contract_refs",
    "ifrontier.services.attestation_reference",
    "ifrontier.services.attestation_registry_common",
    "ifrontier.services.attestation_registry_views",
    "ifrontier.services.attestation_service_adapter",
    "ifrontier.services.attestation_service_schedule",
    "ifrontier.services.attestation_service_challenges",
    "ifrontier.services.attestation_service_review",
    "ifrontier.services.attestation_service_finance",
    "ifrontier.services.contract_rules",
    "ifrontier.services.credit_history_collect",
    "ifrontier.services.credit_history_contracts",
    "ifrontier.services.credit_history_summary",
    "ifrontier.services.credit_history_views",
    "ifrontier.services.credit_history_guarantees",
    "ifrontier.services.credit_history_core",
    "ifrontier.services.evidence_primitives",
    "ifrontier.services.evidence_sources",
    "ifrontier.services.fact_verification",
    "ifrontier.services.fact_verification_core",
    "ifrontier.services.fact_verification_accounts",
    "ifrontier.services.fact_verification_contracts",
    "ifrontier.services.fact_verification_rights_assets",
    "ifrontier.services.fact_verification_news_company",
    "ifrontier.services.fact_verification_plugins",
    "ifrontier.services.news_evidence_retrieval",
    "ifrontier.services.news_evidence_case_adapter",
    "ifrontier.services.news_evidence_contracts",
    "ifrontier.services.news_evidence_disclosure",
    "ifrontier.services.news_evidence_sources",
    "ifrontier.services.news_evidence_news",
    "ifrontier.services.news_evidence_records",
    "ifrontier.services.news_evidence_trace",
    "ifrontier.services.world_facts",
    "ifrontier.services.world_facts_views",
    "ifrontier.services.explanations.access",
    "ifrontier.services.bluegold",
    "ifrontier.services.company_facts",
)


# ---------------------------------------------------------------------------
# Environment / clock / isolation
# ---------------------------------------------------------------------------


def set_clock(iso: str) -> None:
    """Set the deterministic fake game clock used by fixtures and services."""

    os.environ["IF_GAME_TIME_ENABLED"] = "false"
    os.environ["IF_GAME_NOW_UTC"] = iso


@contextlib.contextmanager
def isolated_env(base_dir: str | Path, room_id: str, now_iso: str = T1):
    """Point SQLite at ``base_dir/rooms/<room_id>/ledger.db`` and restore.

    The real ``backend/data`` room can never be reached while this context is
    active; all benchmark rooms live under the output directory.
    """

    base = Path(base_dir).resolve()
    rooms = base / "rooms"
    rooms.mkdir(parents=True, exist_ok=True)
    old_path_fn = sqlite_db._get_db_path
    old_meta_fns = (
        room_meta_module.get_room_meta_path,
        room_meta_module.get_rooms_dir,
        room_meta_module.get_legacy_db_path,
    )
    old_env = {key: os.environ.get(key) for key in _ENV_KEYS}

    def _db_path(rid: str) -> Path:
        room_dir = rooms / str(rid)
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    sqlite_db._get_db_path = _db_path
    room_meta_module.get_room_meta_path = lambda rid: rooms / f"{rid}-meta.json"
    room_meta_module.get_rooms_dir = lambda: rooms
    room_meta_module.get_legacy_db_path = lambda: rooms / "legacy.db"
    for key in _ENV_KEYS:
        os.environ.pop(key, None)
    os.environ["IF_AUTH_REQUIRED"] = "0"
    set_clock(now_iso)
    token = room_id_var.set(room_id)
    try:
        yield room_id
    finally:
        try:
            close_connection(room_id)
        except Exception:
            pass
        try:
            room_id_var.reset(token)
        except Exception:
            room_id_var.set("default")
        sqlite_db._get_db_path = old_path_fn
        (
            room_meta_module.get_room_meta_path,
            room_meta_module.get_rooms_dir,
            room_meta_module.get_legacy_db_path,
        ) = old_meta_fns
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _preload_modules() -> None:
    for name in _PRELOAD:
        try:
            importlib.import_module(name)
        except Exception as exc:  # pragma: no cover - optional modules
            print(f"[bench] preload skipped {name}: {type(exc).__name__}: {exc}", file=sys.stderr)


# ---------------------------------------------------------------------------
# SQL / rows instrumentation
# ---------------------------------------------------------------------------

_ORIGINAL_GET_CONNECTION = sqlite_db.get_connection


def _norm_sql(sql: Any) -> str:
    return re.sub(r"\s+", " ", str(sql or "")).strip()


def _is_select(sql: str) -> bool:
    upper = sql.lstrip().upper()
    return upper.startswith("SELECT") or upper.startswith("WITH")


def _raw_sqlite_connection() -> sqlite3.Connection:
    raw: Any = _ORIGINAL_GET_CONNECTION()
    while not isinstance(raw, sqlite3.Connection) and hasattr(raw, "_conn"):
        raw = raw._conn
    return raw


def _quote_table(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _table_counts() -> dict[str, int]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    out: dict[str, int] = {}
    for row in rows:
        name = str(row["name"])
        try:
            out[name] = int(conn.execute(f"SELECT COUNT(*) AS n FROM {_quote_table(name)}").fetchone()["n"])
        except sqlite3.Error:
            continue
    return out


def _state_summary() -> dict[str, Any]:
    """Lightweight read-only fingerprint for read-only/idempotence checks."""

    conn = get_connection()
    summary: dict[str, Any] = {"tables": {}, "cases_by_status": {}, "cash": {}}

    def _count(table: str) -> int:
        try:
            return int(conn.execute(f"SELECT COUNT(*) AS n FROM {_quote_table(table)}").fetchone()["n"])
        except sqlite3.Error:
            return 0

    for table in (
        "events",
        "ledger_entries",
        "contracts",
        "rights",
        "news",
        "news_deliveries",
        "attestation_cases",
        "attestation_claims",
        "attestation_challenges",
        "attestation_materials",
        "attestation_payments",
        "attestation_adapter_calls",
        "attestation_bond_reservations",
        "news_evidence_packs",
        "news_evidence_items",
        "news_evidence_disclosures",
        "news_evidence_contract_bindings",
        "news_evidence_case_submissions",
        "world_fact_records",
        "company_facts",
        "company_disclosures",
    ):
        summary["tables"][table] = _count(table)
    try:
        for row in conn.execute(
            "SELECT status, COUNT(*) AS n FROM attestation_cases GROUP BY status ORDER BY status"
        ).fetchall():
            summary["cases_by_status"][str(row["status"])] = int(row["n"])
    except sqlite3.Error:
        pass
    try:
        for account in ("user:client", "user:alice", "user:bob", "registry:default:bond", "registry:default:operating"):
            try:
                summary["cash"][account] = round(float(get_snapshot(account).cash), 4)
            except Exception:
                pass
    except Exception:
        pass
    return summary


class _RssSampler(threading.Thread):
    def __init__(self, interval: float = 0.01) -> None:
        super().__init__(name="bench-rss-sampler", daemon=True)
        self.interval = interval
        self._stop_event = threading.Event()
        self.peak_bytes = 0

    def run(self) -> None:
        while not self._stop_event.is_set():
            value = _current_rss_bytes()
            if value and value > self.peak_bytes:
                self.peak_bytes = value
            self._stop_event.wait(self.interval)

    def stop(self) -> int:
        self._stop_event.set()
        self.join(timeout=2.0)
        value = _current_rss_bytes()
        if value and value > self.peak_bytes:
            self.peak_bytes = value
        return self.peak_bytes


def _current_rss_bytes() -> int:
    try:
        if os.name == "nt":
            import ctypes.wintypes as wintypes

            class _PMC(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            kernel32 = ctypes.windll.kernel32
            psapi = ctypes.windll.psapi
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PMC), wintypes.DWORD]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            counters = _PMC()
            counters.cb = ctypes.sizeof(counters)
            handle = kernel32.GetCurrentProcess()
            if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return int(counters.WorkingSetSize)
            return 0
        import resource

        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024
    except Exception:
        return 0


class _ExecStats:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []
        self.rows_fetched = 0
        self.trace_selects = 0
        self.trace_all = 0
        self.trace_sql: list[str] = []

    def record(self, sql: Any, params: Any) -> dict[str, Any]:
        rec = {"sql": _norm_sql(sql), "params": params, "rows_fetched": 0}
        self.records.append(rec)
        return rec


class _CountingCursor:
    def __init__(self, cur: Any, stats: _ExecStats, record: dict[str, Any] | None = None) -> None:
        self._cur = cur
        self._stats = stats
        self._record = record

    def execute(self, sql: Any, params: Any = ()) -> "_CountingCursor":
        record = self._stats.record(sql, params)
        self._record = record
        self._cur.execute(sql, params)
        return self

    def executemany(self, sql: Any, seq: Any) -> "_CountingCursor":
        record = self._stats.record(sql, seq)
        self._record = record
        self._cur.executemany(sql, seq)
        return self

    def fetchall(self) -> list[Any]:
        rows = self._cur.fetchall()
        self._count(len(rows))
        return rows

    def fetchone(self) -> Any:
        row = self._cur.fetchone()
        if row is not None:
            self._count(1)
        return row

    def fetchmany(self, size: int = 1) -> list[Any]:
        rows = self._cur.fetchmany(size)
        self._count(len(rows))
        return rows

    def _count(self, n: int) -> None:
        self._stats.rows_fetched += n
        if self._record is not None:
            self._record["rows_fetched"] += n

    def __iter__(self):
        for row in self._cur:
            self._count(1)
            yield row

    def __enter__(self) -> "_CountingCursor":
        self._cur.__enter__()
        return self

    def __exit__(self, *exc: Any) -> Any:
        return self._cur.__exit__(*exc)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cur, name)


class _CountingConnection:
    def __init__(self, conn: Any, stats: _ExecStats) -> None:
        self._conn = conn
        self._stats = stats

    def execute(self, sql: Any, params: Any = ()) -> _CountingCursor:
        record = self._stats.record(sql, params)
        return _CountingCursor(self._conn.execute(sql, params), self._stats, record)

    def executemany(self, sql: Any, seq: Any) -> _CountingCursor:
        record = self._stats.record(sql, seq)
        return _CountingCursor(self._conn.executemany(sql, seq), self._stats, record)

    def cursor(self, *args: Any, **kwargs: Any) -> _CountingCursor:
        return _CountingCursor(self._conn.cursor(*args, **kwargs), self._stats)

    def __enter__(self) -> "_CountingConnection":
        self._conn.__enter__()
        return self

    def __exit__(self, *exc: Any) -> Any:
        return self._conn.__exit__(*exc)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


@contextlib.contextmanager
def _instrumented_stats(stats: _ExecStats):
    """Patch every loaded ifrontier module's ``get_connection`` to a proxy."""

    originals: dict[Any, Any] = {}
    proxies: dict[int, _CountingConnection] = {}

    def _wrapped():
        base = _ORIGINAL_GET_CONNECTION()
        key = id(base)
        proxy = proxies.get(key)
        if proxy is None:
            proxy = _CountingConnection(base, stats)
            proxies[key] = proxy
        return proxy

    for name, module in list(sys.modules.items()):
        if not name.startswith("ifrontier"):
            continue
        if getattr(module, "get_connection", None) is _ORIGINAL_GET_CONNECTION:
            originals[module] = _ORIGINAL_GET_CONNECTION
            module.get_connection = _wrapped
    try:
        yield stats
    finally:
        for module, original in originals.items():
            module.get_connection = original


def _explain_plan(raw: Any, sql: str, params: Any) -> list[str]:
    try:
        rows = raw.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    except Exception:
        return []
    out: list[str] = []
    for row in rows:
        try:
            out.append(str(row[-1]))
        except Exception:
            out.append(str(tuple(row)))
    return out


def _scan_tables(plan: Sequence[str], table_counts: Mapping[str, int]) -> list[str]:
    scanned: list[str] = []
    for detail in plan:
        upper = detail.upper()
        match = re.match(r"^(SCAN|SEARCH)\s+([A-Za-z_][A-Za-z0-9_]*)", detail)
        if not match:
            continue
        kind, table = match.group(1), match.group(2)
        if kind == "SCAN" and "USING INDEX" not in upper and table in table_counts:
            scanned.append(table)
    return scanned


def _instrumented_run(
    fn: Callable[[], Any],
    *,
    table_counts: Mapping[str, int],
    memory_mode: str = "rss",
    explain: bool = True,
) -> tuple[Any, dict[str, Any], float]:
    """Run ``fn`` once with SQL trace, row proxy, plan estimate and memory."""

    raw = _raw_sqlite_connection()
    stats = _ExecStats()

    def _trace(sql: str) -> None:
        stats.trace_all += 1
        if _is_select(str(sql)):
            stats.trace_selects += 1
            stats.trace_sql.append(_norm_sql(sql))

    raw.set_trace_callback(_trace)
    sampler = None
    use_tm = memory_mode == "tracemalloc"
    if use_tm:
        tracemalloc.start()
    else:
        sampler = _RssSampler()
        sampler.start()
    peak = 0
    t0 = time.perf_counter()
    try:
        with _instrumented_stats(stats):
            result = fn()
        if use_tm:
            peak = int(tracemalloc.get_traced_memory()[1])
        elif sampler is not None:
            peak = sampler.stop()
    finally:
        wall = time.perf_counter() - t0
        if use_tm:
            tracemalloc.stop()
        elif sampler is not None:
            peak = max(peak, sampler.stop())
        raw.set_trace_callback(None)

    plan_by_sql: dict[str, list[str]] = {}
    if explain:
        for rec in stats.records:
            if not _is_select(rec["sql"]):
                continue
            if rec["sql"] in plan_by_sql:
                continue
            plan_by_sql[rec["sql"]] = _scan_tables(_explain_plan(raw, rec["sql"], rec["params"]), table_counts)

    rows_examined = 0
    full_scans: dict[str, dict[str, int]] = defaultdict(lambda: {"scans": 0, "table_rows": 0, "rows_examined_est": 0})
    breakdown: dict[str, dict[str, Any]] = {}
    for rec in stats.records:
        sql = rec["sql"]
        if not _is_select(sql):
            continue
        scanned = plan_by_sql.get(sql, [])
        if explain:
            scan_rows = sum(int(table_counts.get(t, 0)) for t in scanned)
            estimate = max(scan_rows, int(rec["rows_fetched"])) if scanned else int(rec["rows_fetched"])
        else:
            estimate = int(rec["rows_fetched"])
        rows_examined += estimate
        for table in scanned:
            bucket = full_scans[table]
            bucket["scans"] += 1
            bucket["table_rows"] = int(table_counts.get(table, 0))
            bucket["rows_examined_est"] += int(table_counts.get(table, 0))
        key = sql[:220]
        item = breakdown.setdefault(
            key,
            {"sql": sql, "calls": 0, "rows_fetched": 0, "rows_examined_est": 0, "full_scan_tables": Counter()},
        )
        item["calls"] += 1
        item["rows_fetched"] += int(rec["rows_fetched"])
        item["rows_examined_est"] += estimate
        for table in scanned:
            item["full_scan_tables"][table] += 1

    top_sql = sorted(breakdown.values(), key=lambda item: (item["rows_examined_est"], item["calls"]), reverse=True)[:10]
    for item in top_sql:
        item["full_scan_tables"] = dict(item["full_scan_tables"])
    metrics = {
        "sql_selects": int(stats.trace_selects),
        "sql_all": int(stats.trace_all),
        "rows_fetched": int(stats.rows_fetched),
        "rows_examined_est": int(rows_examined),
        "full_scan_tables": {k: {kk: int(vv) for kk, vv in v.items()} for k, v in sorted(full_scans.items())},
        "top_sql": top_sql,
        "peak_memory_bytes": int(peak),
        "peak_memory_mb": round(peak / (1024.0 * 1024.0), 2),
        "memory_mode": memory_mode,
        "explain_plans": bool(explain),
        "sql_distinct": len(plan_by_sql),
    }
    return result, metrics, wall


def _signature(result: Any) -> dict[str, Any]:
    try:
        payload = json.dumps(result, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    except Exception:
        payload = repr(result)
    return {
        "sha256_16": hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16],
        "bytes": len(payload.encode("utf-8")),
    }


def measure(
    label: str,
    fn: Callable[[], Any],
    *,
    repeats: int = 3,
    read_only: bool = True,
    memory_mode: str = "rss",
    explain: bool = True,
    table_counts: Mapping[str, int] | None = None,
    summarize: Callable[[Any], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Measure one callable: instrumented SQL/rows/memory + plain timing runs.

    ``read_only=True`` runs plain repeats for a stable wall-time median and
    verifies the result signature is identical across runs.  ``read_only=False``
    measures exactly one instrumented call and labels the wall time ``wall_i``.
    """

    if table_counts is None:
        table_counts = _table_counts()
    before = _state_summary() if read_only else None
    result, metrics, wall_i = _instrumented_run(fn, table_counts=table_counts, memory_mode=memory_mode, explain=explain)
    sig = _signature(result)
    walls = [wall_i]
    sigs = [sig]
    plain_ok = True
    for _ in range(max(0, int(repeats) - 1) if read_only else 0):
        t0 = time.perf_counter()
        other = fn()
        walls.append(time.perf_counter() - t0)
        other_sig = _signature(other)
        sigs.append(other_sig)
        if other_sig["sha256_16"] != sig["sha256_16"]:
            plain_ok = False
    after = _state_summary() if read_only else None
    plain_walls = walls[1:]
    timing = plain_walls if plain_walls else walls
    row: dict[str, Any] = {
        "label": label,
        "reads": bool(read_only),
        "repeats": int(repeats) if read_only else 1,
        "wall_ms_median": round(statistics.median(timing) * 1000.0, 3),
        "wall_ms_min": round(min(timing) * 1000.0, 3),
        "wall_ms_max": round(max(timing) * 1000.0, 3),
        "wall_ms_instrumented": round(wall_i * 1000.0, 3),
        "signature": sig["sha256_16"],
        "result_bytes": sig["bytes"],
        "deterministic_signature": bool(plain_ok),
        "metrics": metrics,
    }
    if summarize is not None:
        try:
            row["summary"] = summarize(result)
        except Exception as exc:  # pragma: no cover - defensive
            row["summary"] = {"summary_error": f"{type(exc).__name__}: {exc}"}
    if read_only:
        row["read_only_unchanged"] = bool(before == after)
        if before != after:
            row["read_only_diff"] = _diff_summary(before or {}, after or {})
    return row


def _sql_one(sql: str, params: Sequence[Any] = ()) -> Any:
    row = get_connection().execute(sql, tuple(params)).fetchone()
    return row[0] if row is not None else None


def _adapter_call_count() -> int:
    try:
        return int(_sql_one("SELECT COUNT(*) FROM attestation_adapter_calls") or 0)
    except sqlite3.Error:
        return 0


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _diff_summary(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("tables", "cases_by_status", "cash"):
        b = before.get(key) or {}
        a = after.get(key) or {}
        diff = {k: {"before": b.get(k), "after": a.get(k)} for k in sorted(set(b) | set(a)) if b.get(k) != a.get(k)}
        if diff:
            out[key] = diff
    return out


# ---------------------------------------------------------------------------
# Report helpers
# ---------------------------------------------------------------------------


def _fmt_ms(value: Any) -> str:
    try:
        v = float(value)
    except Exception:
        return "-"
    if v >= 1000:
        return f"{v / 1000.0:.2f}s"
    if v >= 1:
        return f"{v:.1f}ms"
    return f"{v:.2f}ms"


def _fmt_scan(metrics: Mapping[str, Any]) -> str:
    scans = metrics.get("full_scan_tables") or {}
    if not scans:
        return "-"
    return ", ".join(
        f"{table}×{bucket['scans']}" + (f"({bucket['table_rows']}r)" if bucket.get("table_rows") else "")
        for table, bucket in scans.items()
    )


def _section_table(rows: Sequence[Mapping[str, Any]], columns: Sequence[tuple[str, str]]) -> str:
    header = "| " + " | ".join(title for title, _ in columns) + " |"
    sep = "|" + "|".join("---" for _ in columns) + "|"
    lines = [header, sep]
    for row in rows:
        cells = []
        for _, key in columns:
            value = row.get(key)
            cells.append(str(value) if value is not None else "-")
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Fixture helpers: accounts, attestation cases
# ---------------------------------------------------------------------------


def _seed_accounts(accounts: Mapping[str, float]) -> None:
    for account_id, cash in accounts.items():
        owner_type = "project" if account_id.startswith("project:") else (
            "service" if account_id.startswith(("registry:", "agency:")) else (
                "external" if account_id.startswith("external:") else "user"
            )
        )
        create_account(account_id, owner_type=owner_type, initial_cash=float(cash))


def _fresh_room(base: str | Path, room: str) -> None:
    """Remove a previous run's room directory under ``base/rooms`` only."""

    rooms = (Path(base).resolve() / "rooms").resolve()
    target = (rooms / room).resolve()
    if rooms not in target.parents:
        raise ValueError(f"refusing to clean a room outside {rooms}: {target}")
    if target.exists():
        import shutil

        shutil.rmtree(target, ignore_errors=True)


_STANDARD_ACCOUNTS = {
    "user:client": 100_000.0,
    "user:other_client": 100_000.0,
    "user:subject": 100_000.0,
    "user:b": 100_000.0,
    "user:mallory": 100_000.0,
    "user:reader": 100_000.0,
    "user:alice": 100_000.0,
    "user:bob": 100_000.0,
    "user:carol": 100_000.0,
    "user:dave": 100_000.0,
    "user:spender": 100_000.0,
    "project:atlas": 100_000.0,
}


def _request(
    *,
    mode: str = "NO_OBJECTION",
    obs_start: str = T1,
    obs_end: str = T2,
    subject_id: str = SUBJECT_ID,
    object_ref: str = "contract:demo-1",
    fee: float = 0.0,
    guarantee_limit: float = 0.0,
    challenge_window_seconds: int = 300,
    **overrides: Any,
) -> dict[str, Any]:
    request = {
        "mode": mode,
        "subject_id": subject_id,
        "object_ref": object_ref,
        "proposition_id": "support-breach",
        "proposition_text": "Subject provided substantive technical support to a competitor during the window",
        "proposition_definition": {
            "definition": "Technical support means paid or unpaid engineering/consulting assistance to a competitor.",
            "positive_examples": ["paid training session for a competitor"],
            "negative_examples": ["public conference talk", "ordinary customer support"],
        },
        "observation_start": obs_start,
        "observation_end": obs_end,
        "fee": fee,
        "guarantee_limit": guarantee_limit,
        "challenge_window_seconds": challenge_window_seconds,
        "adapter_policy": {
            "positive_signals": ["violation", "breach"],
            "negative_signals": ["compliant", "no_violation"],
            "empty_materials_conclusion": "INSUFFICIENT_MATERIAL",
            "no_signal_conclusion": "NOT_FOUND",
        },
    }
    request.update(overrides)
    return request


def _open_case(
    svc: AttestationService,
    *,
    request: Mapping[str, Any],
    key: str,
    now: str = T1,
    client_id: str = CLIENT_ID,
) -> str:
    quote = svc.request_quote(
        actor_id=client_id, service_id=SERVICE_ID, request=request, request_key=key, now=now
    )
    qid = quote["quote_id"]
    offered = svc.respond_to_request(quote_id=qid, actor_id=OPERATOR_ID, decision="ACCEPT", now=now)
    assert offered["status"] == "OFFERED", offered
    accepted = svc.accept_quote(quote_id=qid, actor_id=client_id, now=now)
    assert accepted.get("case_id"), accepted
    return str(accepted["case_id"])


def _submit_material(
    svc: AttestationService,
    *,
    case_id: str,
    actor_id: str,
    key: str,
    signals: Sequence[str] = ("compliant",),
    trigger: bool = False,
    now: str = T1,
) -> str:
    content: dict[str, Any] = {"signals": list(signals)}
    if trigger:
        content["trigger"] = True
    material = svc.submit_material(
        case_id=case_id,
        actor_id=actor_id,
        title=f"bench material {key}",
        text=f"bench material body {key}",
        content=content,
        visibility="CASE_PARTIES",
        request_key=key,
        now=now,
    )
    return str(material["material_id"])


# ---------------------------------------------------------------------------
# 1. Attestation scheduling
# ---------------------------------------------------------------------------


def build_attestation_room(
    base: str | Path, room: str, n: int, variant: str, *, few: int = 5
) -> dict[str, Any]:
    """Build N real attestation cases for the scheduling benchmark.

    variants:
      * ``idle``      N no-objection cases still inside their window;
      * ``few_due``   N-``few`` no-objection + ``few`` periodic cases due at 10:30;
      * ``due_pass``  N no-objection cases, all past their deadline at 11:05;
      * ``periodic``  N periodic cases with one material and one due report at 11:00.
    """

    _fresh_room(base, room)
    with isolated_env(base, room, T1):
        schema_module.init_schema()
        _seed_accounts(_STANDARD_ACCOUNTS)
        svc = AttestationService()
        ids: list[str] = []
        if variant == "periodic":
            for i in range(n):
                case_id = _open_case(
                    svc,
                    request=_request(
                        mode="PERIODIC",
                        report_interval_seconds=1800,
                        report_grace_seconds=0,
                        report_miss_after_seconds=0,
                        observation_start=T1,
                        observation_end=T1_30,
                        object_ref=f"contract:bench-{i}",
                    ),
                    key=f"bench-per-{i}",
                    now=T1,
                )
                _submit_material(
                    svc, case_id=case_id, actor_id=CLIENT_ID, key=f"bench-per-{i}-m1", signals=("compliant",), now=T1
                )
                ids.append(case_id)
        elif variant == "few_due":
            for i in range(n - few):
                ids.append(
                    _open_case(
                        svc,
                        request=_request(object_ref=f"contract:bench-{i}"),
                        key=f"bench-no-{i}",
                        now=T1,
                    )
                )
            for i in range(few):
                case_id = _open_case(
                    svc,
                    request=_request(
                        mode="PERIODIC",
                        observation_start=T1,
                        observation_end=T1_30,
                        report_interval_seconds=1800,
                        report_grace_seconds=0,
                        report_miss_after_seconds=0,
                        object_ref=f"contract:bench-due-{i}",
                    ),
                    key=f"bench-due-{i}",
                    now=T1,
                )
                _submit_material(
                    svc, case_id=case_id, actor_id=CLIENT_ID, key=f"bench-due-{i}-m1", signals=("compliant",), now=T1
                )
                ids.append(case_id)
        else:
            for i in range(n):
                ids.append(
                    _open_case(
                        svc,
                        request=_request(object_ref=f"contract:bench-{i}"),
                        key=f"bench-no-{i}",
                        now=T1,
                    )
                )
        return {
            "room": room,
            "n": n,
            "variant": variant,
            "case_ids": ids,
            "table_counts": _table_counts(),
        }


def _tick_checks(svc: AttestationService, before: Mapping[str, Any]) -> dict[str, Any]:
    after = _state_summary()
    claims = after["tables"].get("attestation_claims", 0) - before["tables"].get("attestation_claims", 0)
    calls = after["tables"].get("attestation_adapter_calls", 0) - before["tables"].get("attestation_adapter_calls", 0)
    cases = after["cases_by_status"]
    return {"new_claims": claims, "new_adapter_calls": calls, "cases_by_status": cases}


def run_attestation_section(
    base: str | Path,
    scales: Sequence[int],
    *,
    repeats: int = 3,
    memory_mode: str = "rss",
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    rooms_meta: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []

    for n in scales:
        # ---- no-objection room: idle tick, all-due tick, repeat tick ----
        room = f"attest-noobj-{n}"
        meta = build_attestation_room(base, room, n, "idle")
        rooms_meta.append({"room": room, "n": n, "variant": "no_objection", "tables": meta["table_counts"]})
        with isolated_env(base, room, T1_30):
            svc = AttestationService(ensure_defaults=False)
            # idle tick at 10:30: no case due, zero adapter calls
            before = _state_summary()
            svc.tick(now=T1_30)
            after_idle = _state_summary()
            tc_idle = _table_counts()
            row = measure(
                "tick idle (0 due)", lambda: svc.tick(now=T1_30), repeats=1, read_only=False, memory_mode=memory_mode, table_counts=tc_idle
            )
            row.update({"section": "attestation", "room": room, "scale": n, "workload": "tick_idle"})
            checks.append(
                {
                    "room": room,
                    "check": "idle tick issues nothing and calls no adapter",
                    "claims_delta": after_idle["tables"]["attestation_claims"] - before["tables"]["attestation_claims"],
                    "adapter_calls_delta": after_idle["tables"]["attestation_adapter_calls"]
                    - before["tables"]["attestation_adapter_calls"],
                    "ok": after_idle["tables"]["attestation_claims"] == before["tables"]["attestation_claims"]
                    and after_idle["tables"]["attestation_adapter_calls"] == before["tables"]["attestation_adapter_calls"],
                }
            )
            rows.append(row)

            # all-due tick at 11:05 (deadline T2+300s): DEFAULT_PASS, still zero adapter calls
            env_state_before = _state_summary()
            tc_due = _table_counts()
            row = measure(
                "tick due no-objection (all N due)",
                lambda: svc.tick(now=T2_5),
                repeats=1,
                read_only=False,
                memory_mode=memory_mode,
                table_counts=tc_due,
            )
            after_due = _state_summary()
            row.update({"section": "attestation", "room": room, "scale": n, "workload": "tick_due_pass"})
            rows.append(row)
            checks.append(
                {
                    "room": room,
                    "check": "all-due no-objection tick issues N DEFAULT_PASS claims with 0 adapter calls",
                    "new_claims": after_due["tables"]["attestation_claims"] - env_state_before["tables"]["attestation_claims"],
                    "new_adapter_calls": after_due["tables"]["attestation_adapter_calls"]
                    - env_state_before["tables"]["attestation_adapter_calls"],
                    "expected_claims": n,
                    "ok": after_due["tables"]["attestation_claims"] - env_state_before["tables"]["attestation_claims"] == n
                    and after_due["tables"]["attestation_adapter_calls"] == env_state_before["tables"]["attestation_adapter_calls"],
                }
            )

            # repeated tick at same instant: idempotent, zero new claims/calls
            tc_rep = _table_counts()
            row = measure(
                "tick repeat at same time (idempotent)",
                lambda: svc.tick(now=T2_5),
                repeats=1,
                read_only=False,
                memory_mode=memory_mode,
                table_counts=tc_rep,
            )
            after_repeat = _state_summary()
            row.update({"section": "attestation", "room": room, "scale": n, "workload": "tick_repeat"})
            rows.append(row)
            checks.append(
                {
                    "room": room,
                    "check": "repeated due tick adds no claim and no adapter call",
                    "new_claims": after_repeat["tables"]["attestation_claims"] - after_due["tables"]["attestation_claims"],
                    "new_adapter_calls": after_repeat["tables"]["attestation_adapter_calls"]
                    - after_due["tables"]["attestation_adapter_calls"],
                    "ok": after_repeat["tables"]["attestation_claims"] == after_due["tables"]["attestation_claims"]
                    and after_repeat["tables"]["attestation_adapter_calls"] == after_due["tables"]["attestation_adapter_calls"],
                }
            )

            # read paths: list cases (subject sees all), single case view, list claims of one case
            tc_read = _table_counts()
            rows.append(
                {
                    **measure(
                        f"list_cases(limit={n})",
                        lambda: svc.list_cases(SUBJECT_ID, limit=n),
                        repeats=repeats,
                        memory_mode=memory_mode,
                        table_counts=tc_read,
                    ),
                    "section": "attestation",
                    "room": room,
                    "scale": n,
                    "workload": "list_cases",
                }
            )
            sample_case = meta["case_ids"][0]
            rows.append(
                {
                    **measure(
                        "get_case (one, with N claims in room)",
                        lambda: svc.get_case(SUBJECT_ID, sample_case, as_of=T3),
                        repeats=repeats,
                        memory_mode=memory_mode,
                        table_counts=tc_read,
                    ),
                    "section": "attestation",
                    "room": room,
                    "scale": n,
                    "workload": "get_case",
                }
            )
            rows.append(
                {
                    **measure(
                        "list_claims (one case)",
                        lambda: svc.list_claims(SUBJECT_ID, sample_case, as_of=T3),
                        repeats=repeats,
                        memory_mode=memory_mode,
                        table_counts=tc_read,
                    ),
                    "section": "attestation",
                    "room": room,
                    "scale": n,
                    "workload": "list_claims",
                }
            )
            rows.append(
                {
                    **measure(
                        "list_services",
                        lambda: svc.list_services(),
                        repeats=repeats,
                        memory_mode=memory_mode,
                        table_counts=tc_read,
                    ),
                    "section": "attestation",
                    "room": room,
                    "scale": n,
                    "workload": "list_services",
                }
            )

        # ---- periodic room: N adapter calls / reports due at T2, then repeat ----
        room_p = f"attest-periodic-{n}"
        meta_p = build_attestation_room(base, room_p, n, "periodic")
        rooms_meta.append({"room": room_p, "n": n, "variant": "periodic", "tables": meta_p["table_counts"]})
        with isolated_env(base, room_p, T1_30):
            svc = AttestationService(ensure_defaults=False)
            before_p = _state_summary()
            tc_p = _table_counts()
            row = measure(
                "tick due periodic (1 report per case, adapter called)",
                lambda: svc.tick(now=T1_30),
                repeats=1,
                read_only=False,
                memory_mode=memory_mode,
                table_counts=tc_p,
            )
            after_p = _state_summary()
            row.update({"section": "attestation", "room": room_p, "scale": n, "workload": "tick_due_periodic"})
            rows.append(row)
            checks.append(
                {
                    "room": room_p,
                    "check": "periodic due tick issues N report claims and N adapter calls",
                    "new_claims": after_p["tables"]["attestation_claims"] - before_p["tables"]["attestation_claims"],
                    "new_adapter_calls": after_p["tables"]["attestation_adapter_calls"]
                    - before_p["tables"]["attestation_adapter_calls"],
                    "expected": n,
                    "ok": after_p["tables"]["attestation_claims"] - before_p["tables"]["attestation_claims"] == n
                    and after_p["tables"]["attestation_adapter_calls"]
                    - before_p["tables"]["attestation_adapter_calls"] == n,
                }
            )
            tc_p2 = _table_counts()
            row = measure(
                "tick repeat periodic (idempotent, 0 adapter calls)",
                lambda: svc.tick(now=T1_30),
                repeats=1,
                read_only=False,
                memory_mode=memory_mode,
                table_counts=tc_p2,
            )
            after_p2 = _state_summary()
            row.update({"section": "attestation", "room": room_p, "scale": n, "workload": "tick_repeat_periodic"})
            rows.append(row)
            checks.append(
                {
                    "room": room_p,
                    "check": "repeated periodic tick adds no claim and no adapter call",
                    "new_claims": after_p2["tables"]["attestation_claims"] - after_p["tables"]["attestation_claims"],
                    "new_adapter_calls": after_p2["tables"]["attestation_adapter_calls"]
                    - after_p["tables"]["attestation_adapter_calls"],
                    "ok": after_p2["tables"]["attestation_claims"] == after_p["tables"]["attestation_claims"]
                    and after_p2["tables"]["attestation_adapter_calls"]
                    == after_p["tables"]["attestation_adapter_calls"],
                }
            )

        # ---- "few due" room: N-5 idle no-objection + 5 due periodic reports ----
        room_f = f"attest-fewdue-{n}"
        meta_f = build_attestation_room(base, room_f, n, "few_due", few=min(5, n))
        rooms_meta.append({"room": room_f, "n": n, "variant": "few_due", "tables": meta_f["table_counts"]})
        with isolated_env(base, room_f, T1_30):
            svc = AttestationService(ensure_defaults=False)
            before_f = _state_summary()
            tc_f = _table_counts()
            row = measure(
                "tick with a few due periodic reports",
                lambda: svc.tick(now=T1_30),
                repeats=1,
                read_only=False,
                memory_mode=memory_mode,
                table_counts=tc_f,
            )
            after_f = _state_summary()
            row.update({"section": "attestation", "room": room_f, "scale": n, "workload": "tick_few_due"})
            rows.append(row)
            checks.append(
                {
                    "room": room_f,
                    "check": "few-due tick runs adapters only for the due cases",
                    "new_claims": after_f["tables"]["attestation_claims"] - before_f["tables"]["attestation_claims"],
                    "new_adapter_calls": after_f["tables"]["attestation_adapter_calls"]
                    - before_f["tables"]["attestation_adapter_calls"],
                    "expected_due": min(5, n),
                    "ok": after_f["tables"]["attestation_adapter_calls"]
                    - before_f["tables"]["attestation_adapter_calls"] == min(5, n),
                }
            )

    return {"rows": rows, "checks": checks, "rooms": rooms_meta}


# ---------------------------------------------------------------------------
# 2. Many contracts referencing one attestation result
# ---------------------------------------------------------------------------


def _cash_transfer(quantity: float = 1.0, *, frm: str = "user:alice", to: str = "user:bob") -> dict[str, Any]:
    return {"from": frm, "to": to, "asset_type": "CASH", "symbol": "CASH", "quantity": float(quantity)}


def _ref_binding(case_id: str, claim_id: str, *, accept_corrections: bool) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "claim_id": claim_id,
        "observation_start": T1,
        "observation_end": T1_30,
        "protocol_version": PROTOCOL,
        "accept_corrections": bool(accept_corrections),
        "accepted_conclusions": ["FOUND"],
    }


def _ref_terms(binding: Mapping[str, Any], *, rules: int) -> dict[str, Any]:
    ref = "attestation:" + attestation_reference.binding_digest(binding)
    rule_list = []
    for index in range(rules):
        rule_list.append(
            {
                "rule_id": f"r{index}",
                "schedule": {"type": "once"},
                "condition": {"op": "==", "left": {"var": ref}, "right": "ACCEPTED"},
                "actions": {"transfers": [_cash_transfer(1.0)]},
            }
        )
    return {"attestation_bindings": [binding], "rules": rule_list}


def _activate_all(service: ContractService, contract_ids: Sequence[str]) -> None:
    for cid in contract_ids:
        service.activate_contract(contract_id=cid, actor_id="user:alice")


def _run_rule_round(service: ContractService, contract_ids: Sequence[str]) -> None:
    for cid in contract_ids:
        service.run_rules(contract_id=cid, actor_id="user:alice")


def _rule_event_count() -> int:
    return int(_sql_one("SELECT COUNT(*) FROM events WHERE event_type LIKE '%rule_executed%'") or 0)


def _last_condition_read() -> str | None:
    row = get_connection().execute(
        "SELECT payload_json FROM events WHERE event_type LIKE '%rule_executed%' ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row["payload_json"])
    except (TypeError, ValueError):
        return None
    reads = ((payload.get("condition_evidence") or {}).get("reads")) or []
    return str(reads[0].get("value")) if reads else None


def _contract_status_counts() -> dict[str, int]:
    return {
        str(row["status"]): int(row["n"])
        for row in get_connection()
        .execute("SELECT status, COUNT(*) AS n FROM contracts GROUP BY status ORDER BY status")
        .fetchall()
    }


def build_contract_ref_room(base: str | Path, room: str, n: int, variant: str) -> dict[str, Any]:
    """Issue one claim, then N contracts binding it (pinned/follow/multi)."""

    _fresh_room(base, room)
    rules = 4 if variant == "multi" else 1
    follow = variant in {"follow", "follow_old"}
    with isolated_env(base, room, T1):
        schema_module.init_schema()
        _seed_accounts(_STANDARD_ACCOUNTS)
        att = AttestationService()
        case_id = _open_case(
            att,
            request=_request(
                mode="EXCEPTION",
                object_ref="contract:bench-ref",
                observation_start=T1,
                observation_end=T1_30,
                challenge_window_seconds=600,
            ),
            key=f"ref-case-{variant}",
            now=T1,
        )
        material_id = _submit_material(
            att, case_id=case_id, actor_id=CLIENT_ID, key=f"ref-m-{variant}", signals=("violation",), trigger=True, now=T1
        )
        report = att.tick(now=T1_30)
        claim_id = next(str(item["claim_id"]) for item in report["exception_reports"] if item["case_id"] == case_id)
        binding = _ref_binding(case_id, claim_id, accept_corrections=follow)
        terms = _ref_terms(binding, rules=rules)
        contracts = ContractService(SqliteEventStore())
        cids: list[str] = []
        for index in range(n):
            cid = contracts.create_contract(
                kind="RULES",
                title=f"bench ref {variant} {index}",
                terms=terms,
                parties=["user:alice", "user:bob"],
                required_signers=["user:alice", "user:bob"],
                actor_id="user:alice",
            )
            contracts.sign_contract(contract_id=cid, signer="user:alice")
            contracts.sign_contract(contract_id=cid, signer="user:bob")
            cids.append(cid)
        if variant != "pinned":
            _activate_all(contracts, cids)
            set_clock(T1_45)
            att.correct_statement(
                case_id=case_id,
                actor_id="registry:default",
                new_conclusion="NOT_FOUND",
                reason="bench correction",
                evidence_refs=[material_id],
                request_key=f"ref-corr-{variant}",
                now=T1_45,
            )
        return {
            "room": room,
            "variant": variant,
            "n": n,
            "case_id": case_id,
            "material_id": material_id,
            "claim_id": claim_id,
            "terms": terms,
            "cid_list": cids,
            "table_counts": _table_counts(),
        }


def run_contract_ref_section(
    base: str | Path,
    scales: Sequence[int],
    *,
    repeats: int = 3,
    memory_mode: str = "rss",
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    rooms: list[dict[str, Any]] = []
    expected = {
        "pinned": {"executed": lambda n: n, "events": lambda n: n, "read": "ACCEPTED", "settled": lambda n: n},
        "follow": {"executed": lambda n: 0, "events": lambda n: n, "read": "NOT_ACCEPTED", "settled": lambda n: 0},
        "follow_old": {"executed": lambda n: n, "events": lambda n: n, "read": "ACCEPTED", "settled": lambda n: n},
        "multi": {"executed": lambda n: 4 * n, "events": lambda n: 4 * n, "read": "ACCEPTED", "settled": lambda n: n},
    }
    for n in scales:
        # Pinned: activation measured, then correction, then run at T2.
        room = f"contract-ref-pinned-{n}"
        meta = build_contract_ref_room(base, room, n, "pinned")
        rooms.append({"room": room, "n": n, "variant": "pinned", "tables": meta["table_counts"]})
        with isolated_env(base, room, T1_30):
            contracts = ContractService(SqliteEventStore())
            tc = _table_counts()

            def _validate_terms() -> list[Any]:
                return [
                    tuple(ContractService._validate_attestation_terms(meta["terms"], contract_id=f"bench-ref-{i}").refs)
                    for i in range(n)
                ]

            rows.append(
                {
                    **measure(
                        "activation validation (pure terms, N contracts)",
                        _validate_terms,
                        repeats=repeats,
                        memory_mode=memory_mode,
                        table_counts=tc,
                    ),
                    "section": "contract_refs",
                    "room": room,
                    "scale": n,
                    "workload": "activate_validation_pure",
                }
            )
            before_act = _state_summary()
            rows.append(
                {
                    **measure(
                        "activate N signed contracts (real activation)",
                        lambda: _activate_all(contracts, meta["cid_list"]),
                        repeats=1,
                        read_only=False,
                        memory_mode=memory_mode,
                        table_counts=tc,
                    ),
                    "section": "contract_refs",
                    "room": room,
                    "scale": n,
                    "workload": "activate_contracts",
                }
            )
            after_act = _state_summary()
            checks.append(
                {
                    "room": room,
                    "check": "activation only changes status/events and resolves no statement (no ledger move)",
                    "ledger_delta": after_act["tables"]["ledger_entries"] - before_act["tables"]["ledger_entries"],
                    "ok": after_act["tables"]["ledger_entries"] == before_act["tables"]["ledger_entries"],
                }
            )
            # correction after activation; then pinned contracts run at T2
            att = AttestationService(ensure_defaults=False)
            att.correct_statement(
                case_id=meta["case_id"],
                actor_id="registry:default",
                new_conclusion="NOT_FOUND",
                reason="bench correction",
                evidence_refs=[meta["material_id"]],
                request_key="ref-corr-pinned",
                now=T1_45,
            )
            set_clock(T2)
            tc2 = _table_counts()
            before_run = _state_summary()
            rows.append(
                {
                    **measure(
                        "run_rules round (pinned version, after correction)",
                        lambda: _run_rule_round(contracts, meta["cid_list"]),
                        repeats=1,
                        read_only=False,
                        memory_mode=memory_mode,
                        table_counts=tc2,
                    ),
                    "section": "contract_refs",
                    "room": room,
                    "scale": n,
                    "workload": "run_rules_pinned",
                }
            )
            after_run = _state_summary()
            executed = _rule_event_count()
            statuses = _contract_status_counts()
            checks.append(
                {
                    "room": room,
                    "check": "pinned binding keeps the old FOUND version after correction and pays once per contract",
                    "rule_events": executed,
                    "expected_rule_events": n,
                    "read_value": _last_condition_read(),
                    "statuses": statuses,
                    "settled": statuses.get("SETTLED", 0),
                    "ledger_delta": after_run["tables"]["ledger_entries"] - before_run["tables"]["ledger_entries"],
                    "expected_ledger_delta": 2 * n,
                    "ok": executed == n
                    and _last_condition_read() == "ACCEPTED"
                    and statuses.get("SETTLED", 0) == n
                    and after_run["tables"]["ledger_entries"] - before_run["tables"]["ledger_entries"] == 2 * n,
                }
            )

        # Follow / follow_old / multi rooms.
        for variant, clock in (("follow", T2), ("follow_old", T1_35), ("multi", T1_35)):
            room_v = f"contract-ref-{variant}-{n}"
            meta_v = build_contract_ref_room(base, room_v, n, variant)
            rooms.append({"room": room_v, "n": n, "variant": variant, "tables": meta_v["table_counts"]})
            with isolated_env(base, room_v, clock):
                contracts = ContractService(SqliteEventStore())
                tc_v = _table_counts()
                before_v = _state_summary()
                rows.append(
                    {
                        **measure(
                            {
                                "follow": "run_rules round (follow corrections, after correction)",
                                "follow_old": "run_rules round (follow corrections, old as_of before correction)",
                                "multi": "run_rules round (4 ref conditions per contract, old as_of)",
                            }[variant],
                            lambda: _run_rule_round(contracts, meta_v["cid_list"]),
                            repeats=1,
                            read_only=False,
                            memory_mode=memory_mode,
                            table_counts=tc_v,
                        ),
                        "section": "contract_refs",
                        "room": room_v,
                        "scale": n,
                        "workload": f"run_rules_{variant}",
                    }
                )
                after_v = _state_summary()
                exp = expected[variant]
                statuses = _contract_status_counts()
                rule_events = _rule_event_count()
                ledger_delta = after_v["tables"]["ledger_entries"] - before_v["tables"]["ledger_entries"]
                read_value = _last_condition_read()
                checks.append(
                    {
                        "room": room_v,
                        "check": {
                            "follow": "following binding sees the corrected NOT_FOUND version -> no payment",
                            "follow_old": "old as_of still sees the old FOUND version (no retroactive rewrite)",
                            "multi": "each of 4 rule conditions resolves the same binding and pays",
                        }[variant],
                        "rule_events": rule_events,
                        "expected_rule_events": exp["events"](n),
                        "read_value": read_value,
                        "statuses": statuses,
                        "ledger_delta": ledger_delta,
                        "expected_ledger_delta": 2 * exp["executed"](n),
                        "ok": rule_events == exp["events"](n)
                        and read_value == exp["read"]
                        and statuses.get("SETTLED", 0) == exp["settled"](n)
                        and ledger_delta == 2 * exp["executed"](n),
                    }
                )
    return {"rows": rows, "checks": checks, "rooms": rooms}


# ---------------------------------------------------------------------------
# 3. Credit history
# ---------------------------------------------------------------------------

_CHALLENGE_POLICY = {
    "eligible": ["PARTIES"],
    "deposit": 200.0,
    "max_challenges": 1,
    "on_overturn": {"payout_amount": 1000.0, "payout_to": "CHALLENGER"},
    "on_uphold": {"review_fee": 100.0, "review_fee_payer": "CHALLENGER"},
    "on_insufficient": {"review_fee": 100.0, "review_fee_payer": "SPLIT"},
}
_REVIEW_POLICY = {"mode": "INDEPENDENT", "reviewer_service_id": "registry:review"}


def build_credit_room(base: str | Path, room: str, n: int) -> dict[str, Any]:
    """Build a rich credit history: statements, challenges, services, contracts, disclosures."""

    _fresh_room(base, room)
    with isolated_env(base, room, T1):
        schema_module.init_schema()
        _seed_accounts({**_STANDARD_ACCOUNTS, "registry:default:bond": 50_000_000.0})
        att = AttestationService()
        challenge_n = max(1, n // 10)
        exception_cases: list[str] = []
        for i in range(n):
            if i < challenge_n:
                req = _request(
                    mode="EXCEPTION",
                    object_ref=f"contract:credit-{i}",
                    guarantee_limit=5000.0,
                    challenge_deposit=200.0,
                    challenge_policy=_CHALLENGE_POLICY,
                    review_policy=_REVIEW_POLICY,
                )
            else:
                req = _request(mode="EXCEPTION", object_ref=f"contract:credit-{i}")
            cid = _open_case(att, request=req, key=f"credit-case-{i}", now=T1)
            signals = ("violation",) if i < challenge_n or i % 2 == 0 else ("compliant",)
            _submit_material(
                att, case_id=cid, actor_id=CLIENT_ID, key=f"credit-m-{i}", signals=signals, trigger=True, now=T1
            )
            exception_cases.append(cid)
        guarantee_cases: list[str] = []
        for i in range(n // 2):
            cid = _open_case(
                att,
                request=_request(mode="NO_OBJECTION", guarantee_limit=1000.0, object_ref=f"contract:guar-{i}"),
                key=f"credit-guar-{i}",
                now=T1,
            )
            guarantee_cases.append(cid)
        report = att.tick(now=T1_30)
        by_case = {str(item["case_id"]): str(item["claim_id"]) for item in report.get("exception_reports") or []}
        # Challenge + independent review for the first challenge_n exception cases.
        for i in range(challenge_n):
            ch = att.submit_challenge(
                case_id=exception_cases[i],
                challenger_id=SUBJECT_ID,
                grounds="bench replacement evidence",
                request_key=f"credit-ch-{i}",
                claim_id=by_case[exception_cases[i]],
                materials=[{"title": "replacement", "text": "replacement evidence", "content": {"signals": ["compliant"]}}],
                now=T1_31,
            )
            att.review_challenge(ch["challenge_id"], now=T1_32)
        # A subject-operated agency (so linked service events are read) + extra agencies.
        att.register_service(operator_id=SUBJECT_ID, service_id="agency:subject", display_name="Subject Agency", now=T1)
        for i in range(n // 10):
            att.register_service(
                operator_id=f"user:operator-{i}", service_id=f"agency:bench-{i}", display_name=f"Bench Agency {i}", now=T1
            )
        # N settled contracts where the subject is the payer/party.
        contracts = ContractService(SqliteEventStore())
        contract_ids: list[str] = []
        terms = {
            "rules": [
                {
                    "rule_id": "r0",
                    "schedule": {"type": "once"},
                    "condition": True,
                    "actions": {"transfers": [_cash_transfer(1.0, frm=SUBJECT_ID, to="user:alice")]},
                }
            ]
        }
        for i in range(n):
            cid = contracts.create_contract(
                kind="RULES",
                title=f"bench credit contract {i}",
                terms=terms,
                parties=[SUBJECT_ID, "user:alice"],
                required_signers=[SUBJECT_ID, "user:alice"],
                actor_id=SUBJECT_ID,
            )
            contracts.sign_contract(contract_id=cid, signer=SUBJECT_ID)
            contracts.sign_contract(contract_id=cid, signer="user:alice")
            contracts.activate_contract(contract_id=cid, actor_id=SUBJECT_ID)
            contracts.run_rules(contract_id=cid, actor_id=SUBJECT_ID)
            contract_ids.append(cid)
        # Publicly disclose some NOT_FOUND statements (at T2_10).
        disclosed: list[str] = []
        target = max(1, n // 5)
        for i in range(challenge_n, n):
            if len(disclosed) >= target:
                break
            if i % 2 == 1:
                att.disclose_statement(claim_id=by_case[exception_cases[i]], actor_id=CLIENT_ID, now=T2_10)
                disclosed.append(by_case[exception_cases[i]])
        return {
            "room": room,
            "n": n,
            "case_count": len(exception_cases) + len(guarantee_cases),
            "claim_count": len(by_case),
            "challenge_count": challenge_n,
            "contract_count": len(contract_ids),
            "service_count": 3 + n // 10,
            "disclosure_count": len(disclosed),
            "table_counts": _table_counts(),
        }


def _credit_summary(result: Mapping[str, Any]) -> dict[str, Any]:
    page = result.get("page") or {}
    return {
        "visible": (result.get("coverage") or {}).get("visible_record_count"),
        "records": len(result.get("records") or []),
        "page_returned": page.get("returned"),
        "has_more": page.get("has_more"),
        "scope": (result.get("view") or {}).get("scope"),
        "access_basis": (result.get("view") or {}).get("access_basis"),
    }


def run_credit_section(
    base: str | Path,
    scales: Sequence[int],
    *,
    repeats: int = 3,
    memory_mode: str = "rss",
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    rooms: list[dict[str, Any]] = []
    for n in scales:
        room = f"credit-{n}"
        meta = build_credit_room(base, room, n)
        rooms.append({"room": room, "n": n, **{k: v for k, v in meta.items() if k != "table_counts"}, "tables": meta["table_counts"]})
        with isolated_env(base, room, T3):
            att = AttestationService(ensure_defaults=False)
            credit = CreditHistoryService(att)
            tc = _table_counts()
            calls_before = _adapter_call_count()
            queries = [
                ("credit_public", "public credit history (limit=500)", lambda: credit.get_credit_history("public", SUBJECT_ID, as_of=T3, limit=500)),
                ("credit_unauthorized", "unauthorised observer credit history (limit=500)", lambda: credit.get_credit_history("user:mallory", SUBJECT_ID, as_of=T3, limit=500)),
                ("credit_self", "self/entitled credit history (limit=500)", lambda: credit.get_credit_history(SUBJECT_ID, SUBJECT_ID, as_of=T3, limit=500)),
                ("credit_operator", "operator/party credit history (limit=500)", lambda: credit.get_credit_history("registry:default", SUBJECT_ID, as_of=T3, limit=500)),
                ("credit_internal", "internal credit history (limit=500)", lambda: credit.get_credit_history(None, SUBJECT_ID, as_of=T3, limit=500)),
                ("credit_self_page1", "self credit history page 1 (limit=20)", lambda: credit.get_credit_history(SUBJECT_ID, SUBJECT_ID, as_of=T3, limit=20)),
                ("credit_public_ghost", "public credit history for unknown subject", lambda: credit.get_credit_history("public", "user:ghost-subject", as_of=T3, limit=100)),
                ("guarantee_self", "guarantee disclosure self", lambda: credit.get_guarantee_disclosure(SUBJECT_ID, SUBJECT_ID, as_of=T3)),
                ("guarantee_public", "guarantee disclosure public", lambda: credit.get_guarantee_disclosure("public", SUBJECT_ID, as_of=T3)),
            ]
            page1 = credit.get_credit_history(SUBJECT_ID, SUBJECT_ID, as_of=T3, limit=20)
            cursor = (page1.get("page") or {}).get("next_cursor")
            if cursor:
                queries.append(
                    (
                        "credit_self_page2",
                        "self credit history page 2 (cursor)",
                        lambda: credit.get_credit_history(SUBJECT_ID, SUBJECT_ID, as_of=T3, limit=20, cursor=cursor),
                    )
                )
            for workload, label, fn in queries:
                rows.append(
                    {
                        **measure(label, fn, repeats=repeats, memory_mode=memory_mode, table_counts=tc, summarize=_credit_summary),
                        "section": "credit",
                        "room": room,
                        "scale": n,
                        "workload": workload,
                    }
                )
            calls_after = _adapter_call_count()
            checks.append(
                {
                    "room": room,
                    "check": "credit-history reads make zero adapter calls",
                    "adapter_calls_delta": calls_after - calls_before,
                    "ok": calls_after == calls_before,
                }
            )
            by_workload = {row["workload"]: row for row in rows if row["room"] == room}
            pub, unauth = by_workload.get("credit_public"), by_workload.get("credit_unauthorized")
            if pub and unauth:
                checks.append(
                    {
                        "room": room,
                        "check": "unauthorised observer receives the identical public-only view",
                        "public_signature": pub["signature"],
                        "unauthorized_signature": unauth["signature"],
                        "public_records": (pub.get("summary") or {}).get("visible"),
                        "ok": pub["signature"] == unauth["signature"],
                    }
                )
    return {"rows": rows, "checks": checks, "rooms": rooms}


# ---------------------------------------------------------------------------
# 4. News evidence: packs, references, trace, holdings, submission, disclosure
# ---------------------------------------------------------------------------


def _evidence_item(variant_id: str, card_id: str, *, sharing: str = "CASE") -> dict[str, Any]:
    return {"kind": "news_variant", "variant_id": variant_id, "card_id": card_id, "sharing": sharing}


def build_news_evidence_room(base: str | Path, room: str, n: int) -> dict[str, Any]:
    """Build news cards/variants/deliveries/ownership, packs, items and disclosures."""

    _fresh_room(base, room)
    pack_count = max(1, n // 2)
    with isolated_env(base, room, T1):
        schema_module.init_schema()
        _seed_accounts(_STANDARD_ACCOUNTS)
        for user in ("user:b", "user:informant", "user:alice", "user:carol"):
            try:
                news_db.create_user(user)
            except Exception:
                pass
        news = NewsService(SqliteEventStore())
        att = AttestationService()
        cards: list[str] = []
        variants: list[str] = []
        for i in range(n):
            card_id, _ = news.create_card(
                kind="LEAK",
                image_anchor_id=None,
                image_uri=None,
                truth_payload={"note": f"bench {i}"},
                symbols=["AAA"],
                tags=["bench"],
                actor_id="user:informant",
                now=T1,
            )
            v1, _ = news.emit_variant(
                card_id=card_id, author_id="user:informant", text=f"bench leak {i} initial", parent_variant_id=None, now=T1
            )
            v2, _ = news.emit_variant(
                card_id=card_id, author_id="user:informant", text=f"bench leak {i} retelling", parent_variant_id=v1, now=T1
            )
            cards.append(card_id)
            variants.extend([v1, v2])
        for i in range(n // 2):
            news.grant_ownership(card_id=cards[i], to_user_id="user:b", granter_id="user:informant", now=T1)
        for vid in variants:
            news.deliver_variant(
                variant_id=vid,
                to_player_id="user:b",
                from_actor_id="user:informant",
                visibility_level="NORMAL",
                delivery_reason="PRIVATE_BRIEF",
                now=T1,
            )
        # One exception case (client user:b) for the case-submission measurement.
        case_id = _open_case(
            att,
            request=_request(mode="EXCEPTION", object_ref="contract:bench-evidence", guarantee_limit=0.0),
            key="ev-case",
            now=T1,
            client_id="user:b",
        )
        svc = NewsEvidenceService(event_store=SqliteEventStore(), attestation=att)
        pack_ids: list[str] = []
        for p in range(pack_count):
            item_specs = [
                _evidence_item(variants[2 * p], cards[p]),
                _evidence_item(variants[2 * p + 1], cards[p]),
                _evidence_item(variants[2 * ((p + 1) % n)], cards[(p + 1) % n]),
            ]
            built = svc.build_pack(
                "user:b",
                items=item_specs,
                purpose="DISPUTE",
                title=f"bench pack {p}",
                request_key=f"bench-pack-{p}",
                now=T1,
            )
            assert built.get("ok"), built
            pack_ids.append(str(built["pack"]["pack_id"]))
        # Disclose all but the last pack to user:alice; keep the last for measurement.
        for p in range(pack_count - 1):
            res = svc.disclose(
                pack_ids[p],
                actor_id="user:b",
                scope_type="READERS",
                reader_ids=["user:alice"],
                now=T1,
            )
            assert res.get("ok"), res
        submit_pack = svc.build_pack(
            "user:b",
            items=[_evidence_item(variants[0], cards[0]), _evidence_item(variants[1], cards[0]), _evidence_item(variants[2], cards[1])],
            purpose="CASE",
            case_id=case_id,
            title="bench submit pack",
            request_key="bench-submit-pack",
            now=T1,
        )
        assert submit_pack.get("ok"), submit_pack
        return {
            "room": room,
            "n": n,
            "cards": cards,
            "variants": variants,
            "pack_ids": pack_ids,
            "submit_pack_id": str(submit_pack["pack"]["pack_id"]),
            "case_id": case_id,
            "pack_count": pack_count,
            "item_count": 3 * pack_count,
            "delivery_count": len(variants),
            "ownership_count": n // 2,
            "disclosure_count": pack_count - 1,
            "table_counts": _table_counts(),
        }


def _evidence_summary(result: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(result, Mapping):
        return {}
    out: dict[str, Any] = {"ok": result.get("ok"), "status": result.get("status"), "view": result.get("view")}
    for key in ("items", "packs", "holdings", "disclosures", "bindings", "submissions", "source_groups", "disclosed_item_ids"):
        if key in result and isinstance(result[key], (list, tuple)):
            out[f"{key}_count"] = len(result[key])
    if isinstance(result.get("dedupe"), Mapping):
        out["dedupe"] = dict(result["dedupe"])
    if isinstance(result.get("page"), Mapping):
        out["page"] = dict(result["page"])
    return out


def run_news_evidence_section(
    base: str | Path,
    scales: Sequence[int],
    *,
    repeats: int = 3,
    memory_mode: str = "rss",
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    rooms: list[dict[str, Any]] = []
    for n in scales:
        room = f"news-evidence-{n}"
        meta = build_news_evidence_room(base, room, n)
        rooms.append({"room": room, "n": n, **{k: v for k, v in meta.items() if k not in {"table_counts", "cards", "variants", "pack_ids"}}, "tables": meta["table_counts"]})
        with isolated_env(base, room, T2):
            att = AttestationService(ensure_defaults=False)
            svc = NewsEvidenceService(event_store=SqliteEventStore(), attestation=att)
            tc = _table_counts()
            calls_before = _adapter_call_count()
            first_pack = meta["pack_ids"][0]
            last_pack = meta["pack_ids"][-1]
            probe_variant = meta["variants"][0]
            probe_card = meta["cards"][0]
            queries = [
                ("reference_variant", "reference one news variant (owned+delivered)", lambda: svc.reference_variant("user:b", variant_id=probe_variant, card_id=probe_card)),
                ("trace_pack", "trace pack (live source re-verification per item)", lambda: svc.trace_pack(first_pack, "user:b")),
                ("get_pack_owner", "get_pack owner view", lambda: svc.get_pack(first_pack, "user:b")),
                ("get_pack_disclosed", "get_pack reader (disclosed partial)", lambda: svc.get_pack(first_pack, "user:alice")),
                ("search_holdings", "search_holdings (owned+delivered+authored)", lambda: svc.search_holdings("user:b", limit=100)),
                ("list_my_evidence", "list_my_evidence (limit=100)", lambda: svc.list_my_evidence("user:b", limit=100)),
                ("list_my_evidence_filtered", "list_my_evidence kind=news_variant (limit=100)", lambda: svc.list_my_evidence("user:b", kind="news_variant", limit=100)),
            ]
            for workload, label, fn in queries:
                rows.append(
                    {
                        **measure(label, fn, repeats=repeats, memory_mode=memory_mode, table_counts=tc, summarize=_evidence_summary),
                        "section": "news_evidence",
                        "room": room,
                        "scale": n,
                        "workload": workload,
                    }
                )
            # Mutating operations: build a fresh pack, submit a pack, disclose the reserved pack.
            build_items = [
                _evidence_item(meta["variants"][0], meta["cards"][0]),
                _evidence_item(meta["variants"][1], meta["cards"][0]),
                _evidence_item(meta["variants"][2], meta["cards"][1]),
            ]
            before_build = _state_summary()
            row = measure(
                "build_pack (3 news items)",
                lambda: svc.build_pack(
                    "user:b",
                    items=build_items,
                    purpose="DISPUTE",
                    title="bench measured pack",
                    request_key="bench-measured-pack",
                    now=T2,
                ),
                repeats=1,
                read_only=False,
                memory_mode=memory_mode,
                table_counts=tc,
                summarize=_evidence_summary,
            )
            row.update({"section": "news_evidence", "room": room, "scale": n, "workload": "build_pack"})
            rows.append(row)
            after_build = _state_summary()
            checks.append(
                {
                    "room": room,
                    "check": "build_pack adds exactly one pack and three items, no events/ledger/adapter calls",
                    "packs_delta": after_build["tables"].get("news_evidence_packs", 0) - before_build["tables"].get("news_evidence_packs", 0),
                    "items_delta": after_build["tables"].get("news_evidence_items", 0) - before_build["tables"].get("news_evidence_items", 0),
                    "events_delta": after_build["tables"].get("events", 0) - before_build["tables"].get("events", 0),
                    "ok": after_build["tables"].get("news_evidence_packs", 0) - before_build["tables"].get("news_evidence_packs", 0) == 1
                    and after_build["tables"].get("news_evidence_items", 0) - before_build["tables"].get("news_evidence_items", 0) == 3
                    and after_build["tables"].get("events", 0) == before_build["tables"].get("events", 0),
                }
            )
            before_submit = _state_summary()
            row = measure(
                "submit_pack_to_case (3 items -> case materials)",
                lambda: svc.submit_pack_to_case(
                    meta["submit_pack_id"], case_id=meta["case_id"], actor_id="user:b", now=T2
                ),
                repeats=1,
                read_only=False,
                memory_mode=memory_mode,
                table_counts=tc,
                summarize=_evidence_summary,
            )
            row.update({"section": "news_evidence", "room": room, "scale": n, "workload": "submit_pack_to_case"})
            rows.append(row)
            after_submit = _state_summary()
            checks.append(
                {
                    "room": room,
                    "check": "submit_pack_to_case becomes 3 real item materials + 1 CASE manifest and one submission row",
                    "materials_delta": after_submit["tables"].get("attestation_materials", 0) - before_submit["tables"].get("attestation_materials", 0),
                    "submissions_delta": after_submit["tables"].get("news_evidence_case_submissions", 0) - before_submit["tables"].get("news_evidence_case_submissions", 0),
                    "ok": after_submit["tables"].get("attestation_materials", 0) - before_submit["tables"].get("attestation_materials", 0) == 4
                    and after_submit["tables"].get("news_evidence_case_submissions", 0) - before_submit["tables"].get("news_evidence_case_submissions", 0) == 1,
                }
            )
            before_disc = _state_summary()
            row = measure(
                "disclose (READERS scope, 3 items)",
                lambda: svc.disclose(
                    last_pack, actor_id="user:b", scope_type="READERS", reader_ids=["user:alice"], now=T2
                ),
                repeats=1,
                read_only=False,
                memory_mode=memory_mode,
                table_counts=tc,
                summarize=_evidence_summary,
            )
            row.update({"section": "news_evidence", "room": room, "scale": n, "workload": "disclose"})
            rows.append(row)
            after_disc = _state_summary()
            checks.append(
                {
                    "room": room,
                    "check": "disclose records one explicit grant without touching ownership/broadcast/events",
                    "disclosures_delta": after_disc["tables"].get("news_evidence_disclosures", 0) - before_disc["tables"].get("news_evidence_disclosures", 0),
                    "events_delta": after_disc["tables"].get("events", 0) - before_disc["tables"].get("events", 0),
                    "ok": after_disc["tables"].get("news_evidence_disclosures", 0) - before_disc["tables"].get("news_evidence_disclosures", 0) == 1
                    and after_disc["tables"].get("events", 0) == before_disc["tables"].get("events", 0),
                }
            )
            calls_after = _adapter_call_count()
            checks.append(
                {
                    "room": room,
                    "check": "news evidence operations make zero adapter calls",
                    "adapter_calls_delta": calls_after - calls_before,
                    "ok": calls_after == calls_before,
                }
            )
    return {"rows": rows, "checks": checks, "rooms": rooms}


# ---------------------------------------------------------------------------
# 5. Fact verification
# ---------------------------------------------------------------------------


def build_fact_room(base: str | Path, room: str, n: int) -> dict[str, Any]:
    """Build N contracts/events/rights/claims plus one news/company/world fact."""

    _fresh_room(base, room)
    with isolated_env(base, room, T1):
        schema_module.init_schema()
        # A room whose news-evidence module is active gets the shared event
        # indexes; rooms that never initialise evidence keep the scan fallback.
        news_evidence_db.ensure_schema()
        _seed_accounts(_STANDARD_ACCOUNTS)
        for user in ("user:alice", "user:bob", "user:carol", "user:dave", "user:rep", "public"):
            try:
                news_db.create_user(user)
            except Exception:
                pass
        contracts = ContractService(SqliteEventStore())
        terms = {
            "rules": [
                {
                    "rule_id": "r0",
                    "schedule": {"type": "once"},
                    "condition": True,
                    "actions": {"transfers": [_cash_transfer(5.0, frm="user:alice", to="user:bob")]},
                }
            ]
        }
        contract_ids: list[str] = []
        for i in range(n):
            cid = contracts.create_contract(
                kind="RULES",
                title=f"bench fact contract {i}",
                terms=terms,
                parties=["user:alice", "user:bob"],
                required_signers=["user:alice", "user:bob"],
                actor_id="user:alice",
            )
            contracts.sign_contract(contract_id=cid, signer="user:alice")
            contracts.sign_contract(contract_id=cid, signer="user:bob")
            contracts.activate_contract(contract_id=cid, actor_id="user:alice")
            contracts.run_rules(contract_id=cid, actor_id="user:alice")
            contract_ids.append(cid)
        right_ids: list[str] = []
        for i in range(max(2, n // 2)):
            rid = f"right:bench-{i}"
            rights_service.issue_credential(
                credential_id=rid,
                kind="SHIPPING_SLOT",
                issuer_id="user:issuer",
                holder_id="user:alice",
                subject_id=f"voyage:bench-{i}",
                event_id=f"issue:right-bench-{i}",
                expires_at=_dt(T5),
                now=T1,
            )
            right_ids.append(rid)
        set_clock(T1_30)
        rights_service.consume_credential(
            credential_id=right_ids[1], holder_id="user:alice", expected_version=1, event_id="use:right-bench-1", now=T1_30
        )
        set_clock(T1)
        att = AttestationService()
        claim_n = max(1, n // 4)
        claim_cases: list[str] = []
        for i in range(claim_n):
            cid = _open_case(
                att,
                request=_request(mode="EXCEPTION", object_ref=f"contract:fact-claim-{i}"),
                key=f"fact-claim-{i}",
                now=T1,
                client_id="user:alice",
            )
            _submit_material(
                att, case_id=cid, actor_id="user:alice", key=f"fact-m-{i}", signals=("violation",), trigger=True, now=T1
            )
            claim_cases.append(cid)
        report = att.tick(now=T1_30)
        by_case = {str(item["case_id"]): str(item["claim_id"]) for item in report.get("exception_reports") or []}
        claim_ids = [by_case[c] for c in claim_cases if c in by_case]
        # One publicly broadcast news variant.
        news = NewsService(SqliteEventStore())
        card_id, _ = news.create_card(
            kind="LEAK", image_anchor_id=None, image_uri=None, truth_payload={"note": "bench"},
            symbols=["AAA"], tags=["bench"], actor_id="user:alice", now=T1,
        )
        variant_id, _ = news.emit_variant(
            card_id=card_id, author_id="user:alice", text="bench public report", parent_variant_id=None, now=T1
        )
        set_clock(T1_30)
        news.broadcast_variant(
            variant_id=variant_id, channel="GLOBAL_MANDATORY", visibility_level="NORMAL", actor_id="user:alice", now=T1_30
        )
        # One approved company disclosure.
        from ifrontier.infra.sqlite.companies import init_company_schema
        from ifrontier.infra.sqlite.securities import upsert_security

        init_company_schema()
        upsert_security(symbol="AAA", sector="TECH", seed_price=10.0)
        set_clock(T1)
        record_company_fact(
            event_id="fact:aaa:bench",
            source_type="PAYMENT_RECEIPT",
            company_id="issuer:AAA",
            symbol="AAA",
            state="DEFAULTED",
            occurred_at=_dt(T1),
            reason="bench missed coupon",
            now=_dt(T1),
        )
        set_clock(T2)
        approve_company_disclosure(
            event_id="fact:aaa:bench", approved_by="registry:approval", disclosed_at=_dt(T2), now=_dt(T2)
        )
        set_clock(T1)
        world_record_fact(
            "bench.world.1",
            kind="EVENT",
            subject="bench-subject",
            occurred_at=_dt(T1),
            scope=["public"],
            attributes={"bench": True},
            evidence={"bench": True},
            source_type="HOST_EVENT",
            source_ref="host:bench",
            now=_dt(T1),
        )
        return {
            "room": room,
            "n": n,
            "contract_ids": contract_ids,
            "right_ids": right_ids,
            "claim_ids": claim_ids,
            "news_variant_id": variant_id,
            "news_card_id": card_id,
            "table_counts": _table_counts(),
        }


def _fact_summary(result: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "fact_type": result.get("fact_type"),
        "status": result.get("status"),
        "provenance": len(result.get("provenance") or []),
        "leads": len(result.get("leads") or []),
        "model_calls": ((result.get("explanation") or {}).get("model_calls")),
    }


def run_fact_verification_section(
    base: str | Path,
    scales: Sequence[int],
    *,
    repeats: int = 3,
    memory_mode: str = "rss",
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    rooms: list[dict[str, Any]] = []
    for n in scales:
        room = f"fact-verify-{n}"
        meta = build_fact_room(base, room, n)
        rooms.append({"room": room, "n": n, **{k: v for k, v in meta.items() if k not in {"table_counts", "contract_ids", "right_ids", "claim_ids"}}, "tables": meta["table_counts"]})
        with isolated_env(base, room, T3):
            tc = _table_counts()
            calls_before = _adapter_call_count()
            before = _state_summary()
            queries: list[tuple[str, str, Callable[[], Any]]] = [
                (
                    "verify_asset_transfer",
                    "verify asset_transfer (CASH from owner)",
                    lambda: verify_asset_transfer(
                        "user:alice", asset_type="CASH", symbol="CASH", from_account="user:alice",
                        period={"from": T1, "to": T2}, as_of=T2,
                    ),
                ),
                (
                    "verify_account_payment",
                    "verify account_payment (owner statement)",
                    lambda: verify_account_payment(
                        "user:alice", account_id="user:alice", period={"from": T1, "to": T2}, as_of=T2
                    ),
                ),
                (
                    "verify_account_payment_denied",
                    "verify account_payment (unauthorised observer)",
                    lambda: verify_account_payment("user:carol", account_id="user:alice", as_of=T2),
                ),
                (
                    "verify_contract_execution",
                    "verify contract_execution",
                    lambda: verify_contract_execution(
                        "user:alice", contract_id=meta["contract_ids"][0], period={"from": T1, "to": T2}, as_of=T2
                    ),
                ),
                (
                    "verify_right_validity",
                    "verify right_validity",
                    lambda: verify_right_validity("user:alice", credential_id=meta["right_ids"][0], as_of=T2),
                ),
                (
                    "verify_right_usage",
                    "verify right_usage",
                    lambda: verify_right_usage(
                        "user:alice", credential_id=meta["right_ids"][1], period={"from": T1, "to": T3}, as_of=T3
                    ),
                ),
                (
                    "verify_statement_issued",
                    "verify statement_issued (named claim)",
                    lambda: verify_statement_issued("user:alice", claim_id=meta["claim_ids"][0], as_of=T3),
                ),
                (
                    "verify_news_publication",
                    "verify news_publication (public broadcast)",
                    lambda: verify_news_publication("public", variant_id=meta["news_variant_id"], as_of=T2),
                ),
                (
                    "verify_company_registration",
                    "verify company_registration (public approved disclosure)",
                    lambda: verify_company_registration("public", symbol="AAA", basis="auto", as_of=T3),
                ),
                (
                    "verify_world_event",
                    "verify world_event (internal occurred)",
                    lambda: verify_world_event("internal:bench", fact_key="bench.world.1", as_of=T3),
                ),
                (
                    "verify_fact_dispatch",
                    "verify_fact generic dispatch (asset_transfer)",
                    lambda: verify_fact(
                        "asset_transfer", "user:alice",
                        {"asset_type": "CASH", "symbol": "CASH", "from_account": "user:alice"},
                        period={"from": T1, "to": T2}, as_of=T2,
                    ),
                ),
                (
                    "investigate_account",
                    "investigate account (authorised)",
                    lambda: investigate("user:alice", "user:alice", as_of=T3, limit=20),
                ),
                (
                    "investigate_company_public",
                    "investigate company (public)",
                    lambda: investigate("public", "issuer:AAA", as_of=T3, limit=20),
                ),
                (
                    "investigate_contract",
                    "investigate contract (party)",
                    lambda: investigate("user:alice", f"contract:{meta['contract_ids'][0]}", as_of=T3, limit=20),
                ),
            ]
            for workload, label, fn in queries:
                rows.append(
                    {
                        **measure(label, fn, repeats=repeats, memory_mode=memory_mode, table_counts=tc, summarize=_fact_summary),
                        "section": "fact_verification",
                        "room": room,
                        "scale": n,
                        "workload": workload,
                    }
                )
            calls_after = _adapter_call_count()
            after = _state_summary()
            checks.append(
                {
                    "room": room,
                    "check": "fact verification/investigation: zero adapter calls and unchanged room state",
                    "adapter_calls_delta": calls_after - calls_before,
                    "state_changed": before != after,
                    "ok": calls_after == calls_before and before == after,
                }
            )
            # expected statuses for the main fact types
            by_workload = {row["workload"]: row for row in rows if row["room"] == room}
            expected = {
                "verify_asset_transfer": "CONFIRMED",
                "verify_account_payment": "CONFIRMED",
                "verify_account_payment_denied": "UNAUTHORIZED",
                "verify_contract_execution": "CONFIRMED",
                "verify_right_validity": "CONFIRMED",
                "verify_right_usage": "CONFIRMED",
                "verify_statement_issued": "CONFIRMED",
                "verify_news_publication": "CONFIRMED",
                "investigate_account": "OK",
            }
            checks.append(
                {
                    "room": room,
                    "check": "fact-type status expectations",
                    "statuses": {k: ((by_workload.get(k) or {}).get("summary") or {}).get("status") for k in expected},
                    "ok": all(
                        ((by_workload.get(k) or {}).get("summary") or {}).get("status") == v for k, v in expected.items()
                    ),
                }
            )
    return {"rows": rows, "checks": checks, "rooms": rooms}


# ---------------------------------------------------------------------------
# 6. World facts (read paths + world-event verification)
# ---------------------------------------------------------------------------


def build_world_facts_room(base: str | Path, room: str, n: int) -> dict[str, Any]:
    _fresh_room(base, room)
    with isolated_env(base, room, T1):
        schema_module.init_schema()
        _seed_accounts(_STANDARD_ACCOUNTS)
        for i in range(n):
            world_record_fact(
                f"bench.world.{i}",
                kind="EVENT",
                subject=f"bench-subject-{i % 10}",
                occurred_at=_dt(T1),
                scope=["public"] if i % 2 == 0 else ["internal"],
                attributes={"bench": i},
                evidence={"bench": i},
                source_type="HOST_EVENT",
                source_ref=f"host:bench:{i}",
                now=_dt(T1),
            )
        return {"room": room, "n": n, "table_counts": _table_counts()}


def run_world_facts_section(
    base: str | Path,
    scales: Sequence[int],
    *,
    repeats: int = 3,
    memory_mode: str = "rss",
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    rooms: list[dict[str, Any]] = []
    for n in scales:
        room = f"world-facts-{n}"
        meta = build_world_facts_room(base, room, n)
        rooms.append({"room": room, "n": n, "tables": meta["table_counts"]})
        with isolated_env(base, room, T3):
            wf = WorldFactsService()
            tc = _table_counts()
            calls_before = _adapter_call_count()
            queries = [
                ("get_fact_internal", "world fact get (internal)", lambda: wf.get_fact("bench.world.0", audience="internal", as_of=T3)),
                ("get_fact_public", "world fact get (public, undisclosed -> None)", lambda: wf.get_fact("bench.world.0", audience="public", as_of=T3)),
                ("list_visible_internal", "world fact list_visible (internal)", lambda: wf.list_visible_facts(audience="internal", as_of=T3)),
                ("list_visible_public", "world fact list_visible (public)", lambda: wf.list_visible_facts(audience="public", as_of=T3)),
                ("verify_world_internal", "verify world_event (internal)", lambda: verify_world_event("internal:bench", fact_key="bench.world.0", as_of=T3)),
                ("verify_world_public", "verify world_event (public)", lambda: verify_world_event("public", fact_key="bench.world.0", as_of=T3)),
            ]
            for workload, label, fn in queries:
                rows.append(
                    {
                        **measure(
                            label, fn, repeats=repeats, memory_mode=memory_mode, table_counts=tc,
                            summarize=lambda result: {"type": type(result).__name__, "len": len(result) if isinstance(result, (list, dict)) else None,
                                                       "status": result.get("status") if isinstance(result, Mapping) else None},
                        ),
                        "section": "world_facts",
                        "room": room,
                        "scale": n,
                        "workload": workload,
                    }
                )
            calls_after = _adapter_call_count()
            checks.append(
                {
                    "room": room,
                    "check": "world-fact reads make zero adapter calls",
                    "adapter_calls_delta": calls_after - calls_before,
                    "ok": calls_after == calls_before,
                }
            )
    return {"rows": rows, "checks": checks, "rooms": rooms}


# ---------------------------------------------------------------------------
# Static structure review
# ---------------------------------------------------------------------------

_STRUCTURE_MODULES = (
    "infra/sqlite/attestations.py",
    "infra/sqlite/news_evidence.py",
    "infra/sqlite/credit_history_read.py",
    "infra/sqlite/schema.py",
    "services/attestation_adapters.py",
    "services/attestation_contract_refs.py",
    "services/attestation_reference.py",
    "services/attestation_registry.py",
    "services/attestation_registry_*.py",
    "services/attestation_service_*.py",
    "services/attestation_services.py",
    "services/contract_rules.py",
    "services/contracts.py",
    "services/credit_history*.py",
    "services/news_evidence*.py",
    "services/fact_verification*.py",
    "services/evidence_*.py",
    "services/world_facts*.py",
)

_STRUCTURE_TESTS = (
    "test_attestation*.py",
    "test_credit_history*.py",
    "test_news_evidence*.py",
    "test_fact_verification*.py",
    "test_world_facts*.py",
    "test_information_economy_performance.py",
    "attestation_fixture.py",
    "attestation_contract_reference_support.py",
    "credit_history_fixture.py",
    "world_facts_test_support.py",
)


def _line_count(path: Path) -> int:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return sum(1 for _ in handle)
    except OSError:
        return 0


def _imports_for(path: Path) -> list[str]:
    out: list[str] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for match in re.finditer(r"^\s*(?:from|import)\s+(ifrontier[\w.]*)", text, re.MULTILINE):
        out.append(match.group(1))
    return sorted(set(out))


def structure_review() -> dict[str, Any]:
    src_root = ROOT / "src" / "ifrontier"
    test_root = ROOT / "tests"
    src_files: dict[str, int] = {}
    for pattern in _STRUCTURE_MODULES:
        for path in sorted(src_root.glob(pattern)):
            if path.is_file():
                src_files[str(path.relative_to(src_root)).replace("\\", "/")] = _line_count(path)
    test_files: dict[str, int] = {}
    for pattern in _STRUCTURE_TESTS:
        for path in sorted(test_root.glob(pattern)):
            if path.is_file():
                test_files[path.name] = _line_count(path)
    over = {name: lines for name, lines in {**src_files, **test_files}.items() if lines > 1200}
    # lightweight dependency edges between the P7 modules (for cycle inspection)
    edges: dict[str, list[str]] = {}
    for rel in src_files:
        path = src_root / rel
        deps = [imp for imp in _imports_for(path) if imp.startswith("ifrontier.services.") or imp.startswith("ifrontier.infra.sqlite.")]
        edges[rel] = deps
    # detect direct 2-cycles between services modules
    cycles: list[list[str]] = []
    seen: set[tuple[str, str]] = set()
    for rel, deps in edges.items():
        if not rel.startswith("services/"):
            continue
        name_a = "ifrontier.services." + rel[len("services/") : -3]
        for dep in deps:
            for other, other_deps in edges.items():
                if not other.startswith("services/"):
                    continue
                name_b = "ifrontier.services." + other[len("services/") : -3]
                if dep == name_b and name_a in other_deps and name_a != name_b:
                    pair = tuple(sorted((name_a, name_b)))
                    if pair not in seen:
                        seen.add(pair)
                        cycles.append(list(pair))
    return {
        "source_lines": src_files,
        "test_lines": test_files,
        "over_1200": over,
        "source_total": sum(src_files.values()),
        "test_total": sum(test_files.values()),
        "direct_service_cycles": sorted(cycles),
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _parse_scales(text: str) -> list[int]:
    values = []
    for part in str(text or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            value = int(part)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"invalid scale: {part!r}") from exc
        if value <= 0:
            raise argparse.ArgumentTypeError("scales must be positive")
        values.append(value)
    if not values:
        raise argparse.ArgumentTypeError("at least one scale is required")
    return values


def _git_head() -> str:
    try:
        import subprocess

        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=str(ROOT.parent), capture_output=True, text=True, timeout=10
        )
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def _render_report(payload: Mapping[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# P7 信息经济性能基准报告")
    lines.append("")
    lines.append(f"- 生成时间：{payload.get('generated_at')}")
    lines.append(f"- Git HEAD：`{payload.get('git_head')}`；Python {payload.get('python')}；SQLite {payload.get('sqlite')}")
    lines.append(f"- 输出目录：`{payload.get('out_dir')}`；房间数据库均在 `{payload.get('out_dir')}/rooms/`")
    lines.append(
        "- 方法：真实隔离 SQLite 房间 + 真实服务 + 离线确定性 adapter；无模型、无网络、未触碰 `backend/data`。"
        "读操作为 1 次带 SQL/行数/EXPLAIN 探针 + 其余纯计时重复；写操作为 1 次带探针运行（wall_i）。"
    )
    lines.append("")
    for section in payload.get("sections") or []:
        title = section.get("title") or section.get("name")
        lines.append(f"## {title}")
        if section.get("note"):
            lines.append("")
            lines.append(section["note"])
        rows = section.get("rows") or []
        if rows:
            columns = section.get("columns") or []
            lines.append("")
            lines.append(_section_table(rows, columns))
        checks = section.get("checks") or []
        if checks:
            lines.append("")
            lines.append("**检查项**")
            lines.append("")
            for check in checks:
                mark = "PASS" if check.get("ok") else "FAIL"
                extras = {k: v for k, v in check.items() if k not in {"ok", "room", "check"}}
                lines.append(f"- [{mark}] {check.get('check')} — `{check.get('room')}` {extras}")
        extra_md = section.get("markdown")
        if extra_md:
            lines.append("")
            lines.append(extra_md)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


_MEASURE_COLUMNS = [
    ("规模", "scale"),
    ("工作负载", "workload"),
    ("wall median", "wall_ms_median"),
    ("wall_i", "wall_ms_instrumented"),
    ("SQL(SELECT/all)", "sql_text"),
    ("rows fetched", "rows_fetched"),
    ("rows examined*", "rows_examined"),
    ("全表扫描*", "full_scans"),
    ("结果大小", "result_size"),
    ("结果摘要", "summary_text"),
    ("只读不变", "read_only_ok"),
]


def _decorate_rows(rows: Sequence[dict[str, Any]]) -> None:
    for row in rows:
        metrics = row["metrics"]
        row["wall_ms_raw"] = row["wall_ms_median"]
        row["wall_i_raw"] = row["wall_ms_instrumented"]
        row["sql_text"] = f"{metrics['sql_selects']}/{metrics['sql_all']}"
        row["rows_fetched"] = metrics["rows_fetched"]
        row["rows_examined"] = metrics["rows_examined_est"]
        row["full_scans"] = _fmt_scan(metrics)
        row["result_size"] = f"{row['result_bytes'] / 1024.0:.1f}KB"
        row["wall_ms_median"] = _fmt_ms(row["wall_ms_median"])
        row["wall_ms_instrumented"] = _fmt_ms(row["wall_ms_instrumented"])
        summary = row.get("summary") or {}
        parts = []
        for key, value in summary.items():
            if key == "dedupe" and isinstance(value, dict):
                parts.append(f"groups={value.get('unique_source_groups')}/{value.get('total_items')}")
            elif isinstance(value, (str, int, float, bool)) and value not in (None, ""):
                parts.append(f"{key}={value}")
        row["summary_text"] = " ".join(parts) or "-"
        row["read_only_ok"] = "yes" if row.get("read_only_unchanged", True) else "NO"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="P7 information-economy benchmark")
    parser.add_argument("--out", default="", help="output directory (default: a fresh dir under %%TEMP%%)")
    parser.add_argument("--scales", default="100,500,1000", type=_parse_scales, help="attestation scales")
    parser.add_argument("--small-scales", default="50,200,500", type=_parse_scales, help="reference/credit/news/fact scales")
    parser.add_argument("--repeats", type=int, default=3, help="plain repeats for read-only measurements")
    parser.add_argument("--memory", choices=("rss", "tracemalloc"), default="rss")
    parser.add_argument(
        "--only",
        default="attestation,contract_refs,credit,news_evidence,fact_verification,world_facts,structure",
        help="comma-separated sections to run",
    )
    parser.add_argument("--json-only", action="store_true")
    args = parser.parse_args(argv)

    sections_wanted = {part.strip() for part in args.only.split(",") if part.strip()}
    if args.out:
        out_dir = Path(args.out).resolve()
    else:
        out_dir = (Path(os.environ.get("TEMP", ".")) / f"ifrontier-p7-bench-{int(time.time())}").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    _preload_modules()
    started = time.perf_counter()
    sections: list[dict[str, Any]] = []

    section_specs: list[tuple[str, str, str, Callable[..., dict[str, Any]], Sequence[int] | None]] = [
        (
            "attestation",
            "1. 认证调度与列表查询",
            "N 个真实案件（NO_OBJECTION / PERIODIC），离线确定性 adapter；`wall_i` 为带 SQL/行数探针的单次写运行，读操作 wall 为纯计时中位数。",
            run_attestation_section,
            args.scales,
        ),
        (
            "contract_refs",
            "2. 多合同引用同一认证",
            "N 份合约绑定同一 case/claim；固定版/跟随更正/旧 as_of 各用独立房间，避免互相污染。`multi` 为每份合约 4 条规则条件，用于观察每条件是否重复解析。",
            run_contract_ref_section,
            args.small_scales,
        ),
        (
            "credit",
            "3. 信用历史",
            "同一房间内 N 个例外认证案（含 N/10 挑战与复核）、N/2 保证案、N 份已结算合同、N/10+1 个服务与 N/5 条公开披露。公开/未授权/本人/机构/内部/分页/无记录/担保披露；全部只读。",
            run_credit_section,
            args.small_scales,
        ),
        (
            "news_evidence",
            "4. 情报证据",
            "N 张新闻卡×2 版本、2N 次投递、N/2 张所有权、N/2 个 pack（每 pack 3 项，含同源组）与 N/2-1 条披露；另测 reference/trace/holdings/list_my_evidence/build/submit/disclose。",
            run_news_evidence_section,
            args.small_scales,
        ),
        (
            "fact_verification",
            "5. 事实核验",
            "同一房间内 N 份已执行合同（事件/账本）、N/2 个 RIGHT、N/4 条认证声明、1 条公开新闻广播、1 条已批准公司披露与 1 条世界事实；覆盖全部 9 类 fact_type、拒绝路径与 investigate。",
            run_fact_verification_section,
            args.small_scales,
        ),
        (
            "world_facts",
            "6. 世界事实",
            "N 条世界事实（一半 public scope、一半 internal scope，均未发布）；测内部/公开读取与 world_event 核验。",
            run_world_facts_section,
            args.small_scales,
        ),
    ]
    for name, title, note, runner, scales in section_specs:
        if name not in sections_wanted:
            continue
        print(f"[bench] {name} scales {list(scales)} ...", flush=True)
        section_started = time.perf_counter()
        result = runner(out_dir, scales, repeats=args.repeats, memory_mode=args.memory)
        _decorate_rows(result["rows"])
        sections.append(
            {
                "name": name,
                "title": title,
                "note": note,
                "columns": _MEASURE_COLUMNS,
                "rows": result["rows"],
                "checks": result["checks"],
                "raw": {"rooms": result.get("rooms") or []},
            }
        )
        print(f"[bench] {name} done in {time.perf_counter() - section_started:.1f}s", flush=True)

    if "structure" in sections_wanted:
        print("[bench] structure review ...", flush=True)
        structure = structure_review()
        src_rows = [{"file": name, "lines": lines} for name, lines in sorted(structure["source_lines"].items(), key=lambda kv: (-kv[1], kv[0]))]
        test_rows = [{"file": name, "lines": lines} for name, lines in sorted(structure["test_lines"].items(), key=lambda kv: (-kv[1], kv[0]))]
        sections.append(
            {
                "name": "structure",
                "title": "7. 结构复审（行数 / 超长文件 / 直接循环依赖）",
                "note": (
                    f"源码 {len(src_rows)} 个文件合计 {structure['source_total']} 行；测试/夹具 {len(test_rows)} 个文件合计 {structure['test_total']} 行。"
                    f"超过 1200 行的文件：{structure['over_1200'] or '无'}。"
                    f"services 内直接双向 import：{structure['direct_service_cycles'] or '未发现'}。"
                ),
                "columns": [("文件", "file"), ("行数", "lines")],
                "rows": src_rows + test_rows,
                "checks": [],
                "raw": structure,
            }
        )

    payload: dict[str, Any] = {
        "schema": "ifrontier.p7.bench.v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "git_head": _git_head(),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "out_dir": str(out_dir),
        "elapsed_seconds": round(time.perf_counter() - started, 2),
        "sections": sections,
    }
    # keep raw per-section payloads out of the markdown but in JSON
    for section in payload["sections"]:
        section.pop("raw", None)
    payload["elapsed_seconds"] = round(time.perf_counter() - started, 2)
    report = _render_report(payload)
    (out_dir / "report.md").write_text(report, encoding="utf-8")
    (out_dir / "results.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    if not args.json_only:
        print(report)
    print(f"[bench] wrote {out_dir / 'report.md'} and results.json in {payload['elapsed_seconds']}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
