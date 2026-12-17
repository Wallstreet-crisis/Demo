"""Repeatable local benchmark for the read-only economic explanation service.

Design 15 §4.2 asks for long-game query volume and latency measurements of
``_load_all_events`` / ``_all_right_events`` before claiming a performance
regression.  This tool builds *isolated* SQLite rooms (never the real
``backend/data`` or player rooms) with a real blue-gold scenario plus a large,
schema-isomorphic history of contracts, ledger entries and rights, then measures
the public explanation queries and the internal loaders that dominate them.

Data construction (recorded in the emitted report)
---------------------------------------------------
1. A small "template" room is produced by the **real** services:
   ``ContractService.create_contract / sign_contract / activate_contract /
   run_rules`` with a CASH + RIGHT rule, real ``rights.issue_credential`` and a
   real ``EventEnvelope[NewsBroadcastedPayload]`` appended through
   ``SqliteEventStore``.  One template deal therefore carries genuine
   ``condition_evidence`` / ``transfer_evidence`` payloads.
2. Every benchmark room first runs the real blue-gold scenario
   (``BlueGoldScenarioService``) so ``explain_public_history`` and
   ``explain_role_review`` have genuine scenario state, and creates two real
   ACTIVE interval-rule contracts (so ``explain_contract`` control / pending
   control paths and the ``explain_account_period`` fan-out are exercised).
3. The remaining event budget is filled by **replicating the template deal's
   already-persisted rows** with fresh deterministic ids: contract row, the
   five contract events (created/signed×2/activated/rule_executed), four ledger
   entries, the rights row and two right_events.  One replicated
   ``news.broadcasted`` event is added per deal to model background news.
   Every timestamp, account, credential, settlement id and recorded balance is
   remapped consistently; the recorded ``cash:<payer>`` read in
   ``condition_evidence`` equals the payer's actual running balance at that
   execution time.
   Copied receipt payloads that carry the clause-version binding
   (``rule_executed``, and ``settled`` / ``defaulted`` if the template ever
   emits them) get ``terms_digest`` / ``terms_rules_count`` recomputed from the
   remapped contract terms using the real event writer's canonicalisation;
   legacy payloads without those fields stay legacy (no fabricated digest).
4. Accounts are created only through ``create_account`` (initial funding is
   not part of the ledger by design).  No balance is UPDATEd directly and no
   balance is written without a corresponding ledger row: each replicated
   account's closing cash equals ``opening_implied + SUM(ledger deltas)`` and
   this identity is asserted for every payer/payee account before measurement.
   Replicated deals are *not* replayed through balance-updating helpers:
   ``create_account`` is called with the account's intended closing cash, then
   the real blue-gold and live contracts move cash through real execution; the
   copied ledger rows explain the implied opening (0 for payees,
   ``10000 + 7000*(n-1)`` for payers).  This is a schema-isomorphic fixture,
   not a claim that 16k deals were individually re-executed.
   Background ``news.broadcasted`` rows use the real
   ``EventEnvelope[NewsBroadcastedPayload]`` schema through the event store;
   the full news delivery pipeline is only run for the real blue-gold
   scenario, not for every replicated row.  Explanations never read the news
   tables.

Event budget: exactly 1000 / 10000 / 100000 ``events`` rows.  Ledger entries
and right_events grow proportionally (4 and 2 per replicated deal).

Read-only guarantee: every measured call is a SELECT-only explanation.  A
logical fingerprint (all table counts, account cash, contract statuses,
rights state, game_meta hash, events payload length sum, ``total_changes`` and
``PRAGMA data_version``) is captured before and after measurements and must be
identical.  No model, network or real player database is touched.

Metrics
-------
* wall time: repeated runs; median / min / max / first; result signature is
  compared across repeats to prove deterministic output.
* SQL: SELECT statements counted with ``sqlite3.Connection.set_trace_callback``.
* rows fetched: rows returned to Python (counting cursor proxy).
* rows examined (estimate): ``EXPLAIN QUERY PLAN`` of every executed SELECT is
  inspected; a full table ``SCAN`` is charged the current row count of that
  table, index ``SEARCH`` is charged the fetched rows.  This is what exposes
  ``WHERE event_id = ?`` / ``WHERE account_id = ?`` scans on an unindexed
  ``ledger_entries`` table: only a few rows are *fetched* but every ledger row
  is examined.  The estimate is labelled ``*`` and is not a SQLite internal
  counter.
* result JSON bytes, peak process working-set memory sampled every ~10 ms
  (``tracemalloc`` can be selected with ``--tracemalloc`` for a Python-level
  allocation peak at the cost of ~3-4x wall time), DB/WAL bytes.
* repeat/caching: there is no result cache in the explanation service; first
  vs median and result stability are reported.  ``*-cache hits*`` is therefore
  0 by construction.
* two-thread concurrent reads (separate thread-local connections, WAL) against
  serial hashes, plus a before/after fingerprint.

Usage
-----
    $env:PYTHONPATH='E:\\GitClone\\Demo\\pytest-tmp-check\\shim;E:\\GitClone\\Demo\\backend\\src'
    $env:PYTHONDONTWRITEBYTECODE='1'
    E:\\CondaEnvs\\ifrontier\\python.exe backend\\tools\\bench_economic_explain.py `
        --scales 1000,10000,100000 --repeats 3 `
        --out pytest-tmp-check\\perf-bench\\bench-run

Defaults write results to a fresh directory under ``%TEMP%`` and print the
tables.  ``--quadratic`` adds a hub-account scaling probe for the
``explain_account_period`` flow-sort path; ``--profile`` runs cProfile on the
largest scale and on the largest hub room.

The script never modifies production code or the explanation modules.  Any
index / query / cache suggestion is recorded in the report only.
"""

from __future__ import annotations

import argparse
import contextlib
import cProfile
import ctypes
import hashlib
import json
import math
import os
import platform
import pstats
import re
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
import tracemalloc
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# Paths / constants
# ---------------------------------------------------------------------------

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
SRC_DIR = BACKEND_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

# Real application modules.  Imports happen before the counting proxy is
# installed; the proxy patches ``get_connection`` in every already-imported
# ``ifrontier.*`` module that holds a direct reference to it.
import ifrontier.infra.sqlite.db as db_module
import ifrontier.infra.sqlite.contracts  # noqa: F401  (bound get_connection)
import ifrontier.infra.sqlite.ledger  # noqa: F401
import ifrontier.infra.sqlite.rights  # noqa: F401
from ifrontier.domain.events.envelope import (
    EventActor,
    EventEnvelope,
    EventEnvelopeJson,
)
from ifrontier.domain.events.payloads import NewsBroadcastedPayload
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.ledger import create_account
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.services import rights as rights_service
from ifrontier.services import bluegold as bluegold_module
import ifrontier.services.account_report  # noqa: F401
from ifrontier.services.contracts import ContractService
from ifrontier.services.economic_explain import (
    compare_account_paths,
    explain_account_period,
    explain_contract,
    explain_contract_execution,
    explain_public_history,
    explain_role_review,
    explain_settlement_event,
)
from ifrontier.services.explanations.accounts import (
    _all_right_events,
    _contracts_involving_account,
    _event_economic_time_maps,
    _event_economic_time_maps_for_event_ids,
    _ledger_entries_for_account,
)
from ifrontier.services.explanations.sources import (
    _query_events_by_settlement_event_id,
    _ledger_entries_for_event,
    _load_all_events,
    _right_events_for_account,
    _right_events_for_credential,
)

# ---------------------------------------------------------------------------
# Fixture constants (all timestamps are UTC; IF_GAME_TIME_ENABLED=false)
# ---------------------------------------------------------------------------

TEMPLATE_T0 = "2026-01-01T00:00:00+00:00"
TEMPLATE_T1 = "2026-01-01T01:00:00+00:00"
TEMPLATE_T2 = "2026-01-01T02:00:00+00:00"

HORIZON_BASE = datetime(2026, 4, 1, 0, 0, 0, tzinfo=timezone.utc)
HORIZON_DAYS = 240
REFERENCE_NOW = "2026-12-31T00:00:00+00:00"
LIVE_AT = "2026-12-01T00:00:00+00:00"
WINDOW_FROM = (HORIZON_BASE + timedelta(days=0.4 * HORIZON_DAYS)).isoformat()
WINDOW_TO = (HORIZON_BASE + timedelta(days=HORIZON_DAYS + 2)).isoformat()

BLUEGOLD_D1 = "2026-12-16T09:00:00+00:00"
BLUEGOLD_D2_12 = "2026-12-17T12:00:00+00:00"
BLUEGOLD_D2_15 = "2026-12-17T15:00:00+00:00"
BLUEGOLD_D3_12 = "2026-12-18T12:00:00+00:00"

N_ACCOUNTS = 100  # payer/payee rotation for the main dataset
LIVE_CONTRACT_COUNT = 2
LIVE_EVENTS_PER_CONTRACT = 5  # created + signed*2 + activated + rule_executed
LIVE_CASH = 100.0

_BENCH_NS = uuid.uuid5(uuid.NAMESPACE_URL, "ifrontier.economic_explain.bench.v1")

# Environment keys that could otherwise point tests/benchmarks at another
# clock or another player-like configuration.  Saved and restored by
# ``isolated_env``.
_ENV_KEYS = (
    "IF_GAME_TIME_ENABLED",
    "IF_GAME_NOW_UTC",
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
)

_TEMPLATE_CACHE: Dict[str, Dict[str, Any]] = {}

# ---------------------------------------------------------------------------
# Process memory sampling (Windows working set; portable fallbacks)
# ---------------------------------------------------------------------------

_WIN_PMC_CLASS: Any = None
_WIN_KERNEL32: Any = None
_WIN_GET_PROCESS_MEMORY: Any = None
if os.name == "nt":
    try:
        from ctypes import wintypes

        class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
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

        _WIN_PMC_CLASS = _PROCESS_MEMORY_COUNTERS
        # Set argtypes/restype explicitly: the pseudo handle from
        # GetCurrentProcess() must be passed as a real HANDLE, not a 32-bit int.
        _WIN_KERNEL32 = ctypes.windll.kernel32
        _WIN_KERNEL32.GetCurrentProcess.restype = wintypes.HANDLE
        _WIN_PSAPI = ctypes.windll.psapi
        _WIN_PSAPI.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
            wintypes.DWORD,
        ]
        _WIN_PSAPI.GetProcessMemoryInfo.restype = wintypes.BOOL
        _WIN_GET_PROCESS_MEMORY = _WIN_PSAPI.GetProcessMemoryInfo
    except Exception:  # pragma: no cover - non-Windows / restricted
        _WIN_PMC_CLASS = None


def _current_rss_bytes() -> Optional[int]:
    """Current process working set (Windows) or max RSS (POSIX), if available."""

    if _WIN_PMC_CLASS is not None:
        try:
            counters = _WIN_PMC_CLASS()
            counters.cb = ctypes.sizeof(counters)
            handle = _WIN_KERNEL32.GetCurrentProcess()
            ok = _WIN_GET_PROCESS_MEMORY(handle, ctypes.byref(counters), counters.cb)
            if ok:
                return int(counters.WorkingSetSize)
        except Exception:
            return None
    try:
        import resource

        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024
    except Exception:
        return None


class _RssSampler(threading.Thread):
    def __init__(self, interval: float = 0.01) -> None:
        super().__init__(name="bench-rss-sampler", daemon=True)
        self.interval = interval
        self._stop_event = threading.Event()
        self.peak_bytes = 0
        self.samples = 0

    def run(self) -> None:
        while not self._stop_event.is_set():
            value = _current_rss_bytes()
            if value:
                self.samples += 1
                if value > self.peak_bytes:
                    self.peak_bytes = value
            self._stop_event.wait(self.interval)

    def stop(self) -> int:
        self._stop_event.set()
        self.join(timeout=2.0)
        value = _current_rss_bytes()
        if value and value > self.peak_bytes:
            self.peak_bytes = value
        return self.peak_bytes


# ---------------------------------------------------------------------------
# Isolated room environment
# ---------------------------------------------------------------------------


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def set_clock(iso: str) -> None:
    """Set the deterministic fake game clock used by the fixtures."""

    os.environ["IF_GAME_TIME_ENABLED"] = "false"
    os.environ["IF_GAME_NOW_UTC"] = iso


@contextlib.contextmanager
def isolated_env(base_dir: str | Path, room_id: str, now_iso: str = REFERENCE_NOW):
    """Point sqlite at ``base_dir/<room_id>/ledger.db`` and restore everything.

    The original ``db._get_db_path`` is restored on exit, so the real
    ``backend/data`` and player rooms can never be reached by this module.
    """

    base = Path(base_dir).resolve()
    base.mkdir(parents=True, exist_ok=True)
    old_path_fn = db_module._get_db_path
    old_env = {key: os.environ.get(key) for key in _ENV_KEYS}
    old_room_token = None

    def _db_path(rid: str) -> Path:
        room_dir = base / str(rid)
        room_dir.mkdir(parents=True, exist_ok=True)
        return room_dir / "ledger.db"

    db_module._get_db_path = _db_path
    for key in _ENV_KEYS:
        os.environ.pop(key, None)
    set_clock(now_iso)
    old_room_token = room_id_var.set(room_id)
    try:
        yield room_id
    finally:
        try:
            close_connection(room_id)
        except Exception:
            pass
        try:
            room_id_var.reset(old_room_token)
        except Exception:
            room_id_var.set("default")
        db_module._get_db_path = old_path_fn
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _assert_isolated(base_dir: str | Path, room: str) -> Path:
    base = Path(base_dir).resolve()
    path = Path(db_module._get_db_path(room)).resolve()
    if base not in path.parents:
        raise RuntimeError(f"refusing to use non-isolated db path: {path}")
    return path


# ---------------------------------------------------------------------------
# Real template deal (real services)
# ---------------------------------------------------------------------------


def _build_template(base_dir: str | Path) -> Dict[str, Any]:
    room = f"_template-{uuid.uuid4().hex[:8]}"
    with isolated_env(base_dir, room, TEMPLATE_T0):
        _assert_isolated(base_dir, room)
        init_schema()
        create_account("user:alice", owner_type="user", initial_cash=10000.0)
        create_account("user:bob", owner_type="user", initial_cash=0.0)
        create_account("user:issuer", owner_type="user", initial_cash=0.0)
        rights_service.issue_credential(
            credential_id="right:slot:0001",
            kind="TRANSFERABLE_RIGHT",
            issuer_id="user:issuer",
            holder_id="user:alice",
            subject_id="slot:0001",
            event_id="issue:slot:0001",
            expires_at=datetime.fromisoformat(TEMPLATE_T0) + timedelta(days=365),
            now=TEMPLATE_T0,
        )
        service = ContractService(SqliteEventStore())
        rule = {
            "rule_id": "r1",
            "schedule": {"type": "once"},
            "condition": {"op": ">=", "left": {"var": "cash:user:alice"}, "right": 500},
            "actions": {
                "transfers": [
                    {
                        "from": "user:alice",
                        "to": "user:bob",
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": 7000.0,
                    },
                    {
                        "from": "user:alice",
                        "to": "user:bob",
                        "asset_type": "RIGHT",
                        "symbol": "right:slot:0001",
                        "quantity": 1.0,
                    },
                ]
            },
        }
        contract_id = service.create_contract(
            kind="RULES",
            title="bench deal template",
            terms={"rules": [rule]},
            parties=["user:alice", "user:bob"],
            required_signers=["user:alice", "user:bob"],
            actor_id="user:alice",
            trigger_policy=None,
        )
        service.sign_contract(contract_id=contract_id, signer="user:alice")
        service.sign_contract(contract_id=contract_id, signer="user:bob")
        set_clock(TEMPLATE_T1)
        service.activate_contract(contract_id=contract_id, actor_id="user:alice")
        service.run_rules(contract_id=contract_id, actor_id="user:alice")

        # A real news.broadcasted envelope persisted through the real event
        # store.  The benchmark only needs the persisted event row (the
        # explanation service never reads the news tables), so the full news
        # delivery pipeline is not invoked here; the payload schema is the
        # production NewsBroadcastedPayload.
        set_clock(TEMPLATE_T2)
        news_at = datetime.fromisoformat(TEMPLATE_T2)
        news_payload = NewsBroadcastedPayload(
            broadcast_id=str(uuid.uuid4()),
            card_id=str(uuid.uuid4()),
            variant_id=str(uuid.uuid4()),
            channel="public",
            delivered_count=3,
            broadcasted_at=news_at,
        )
        news_env = EventEnvelope[NewsBroadcastedPayload](
            event_type=EventType.NEWS_BROADCASTED,
            occurred_at=news_at,
            correlation_id=uuid.uuid4(),
            actor=EventActor(user_id="user:bluegold"),
            payload=news_payload,
        )
        SqliteEventStore().append(EventEnvelopeJson.from_envelope(news_env))

        conn = get_connection()
        contract_row = dict(conn.execute("SELECT * FROM contracts").fetchone())
        event_rows = [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY rowid")]
        ledger_rows = [dict(r) for r in conn.execute("SELECT * FROM ledger_entries ORDER BY rowid")]
        right_row = dict(conn.execute("SELECT * FROM rights").fetchone())
        right_event_rows = [dict(r) for r in conn.execute("SELECT * FROM right_events ORDER BY rowid")]

    contract_events = [
        row for row in event_rows if "NEWS_BROADCASTED" not in str(row["event_type"]).upper()
    ]
    news_events = [
        row for row in event_rows if "NEWS_BROADCASTED" in str(row["event_type"]).upper()
    ]
    rule_event = next(
        row for row in contract_events if "RULE_EXECUTED" in str(row["event_type"]).upper()
    )
    rule_payload = json.loads(rule_event["payload_json"])
    news_payload_row = json.loads(news_events[0]["payload_json"])
    tpl = {
        "contract": contract_row,
        "contract_events": contract_events,
        "news_event": news_events[0],
        "news_payload": news_payload_row,
        "ledger": ledger_rows,
        "right": right_row,
        "right_events": right_event_rows,
        "ids": {
            "contract_id": str(contract_row["contract_id"]),
            "settlement_id": str(rule_payload["settlement_event_id"]),
            "credential_id": str(right_row["credential_id"]),
            "title": str(contract_row["title"]),
            "broadcast_id": str(news_payload_row["broadcast_id"]),
            "card_id": str(news_payload_row["card_id"]),
            "variant_id": str(news_payload_row["variant_id"]),
        },
    }
    # The replication code relies on these structural facts.  Fail loudly
    # instead of silently producing a non-isomorphic dataset if the engine
    # changes the number of emitted events or the evidence fields.
    assert len(contract_events) == 5, [e["event_type"] for e in contract_events]
    assert len(news_events) == 1
    assert len(ledger_rows) == 4
    assert len(right_event_rows) == 2
    assert "condition_evidence" in rule_payload and "transfer_evidence" in rule_payload
    if rule_payload.get("terms_digest") is not None:
        assert rule_payload["terms_digest"] == ContractService._terms_digest(
            json.loads(contract_row["terms_json"])
        )
    assert contract_row["status"] == "SETTLED"
    return tpl


def _template_data(base_dir: str | Path) -> Dict[str, Any]:
    key = str(Path(base_dir).resolve())
    if key not in _TEMPLATE_CACHE:
        _TEMPLATE_CACHE[key] = _build_template(base_dir)
    return _TEMPLATE_CACHE[key]


# ---------------------------------------------------------------------------
# Deterministic id / row replication helpers
# ---------------------------------------------------------------------------


def _det_uuid(*parts: Any) -> str:
    """Deterministic UUID-shaped id (blake2b); much cheaper than uuid5 at 100k."""

    raw = hashlib.blake2b(
        ":".join(str(p) for p in parts).encode("utf-8"), digest_size=16
    ).hexdigest()
    return f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:32]}"


def _norm_sql(sql: str) -> str:
    return " ".join(str(sql or "").split())


def _replace_tokens(value: Any, tokens: Sequence[Tuple[str, str]]) -> Any:
    if isinstance(value, str):
        text = value
        for old, new in tokens:
            if old:
                text = text.replace(old, new)
        return text
    if isinstance(value, list):
        return [_replace_tokens(item, tokens) for item in value]
    if isinstance(value, dict):
        # Receipt payloads may key maps by account id (e.g. shortfall_by_from
        # in a defaulted/settled receipt); remap those keys too so a copied
        # settle/defaulted payload stays internally consistent.
        return {
            (_replace_tokens(key, tokens) if isinstance(key, str) else key): _replace_tokens(item, tokens)
            for key, item in value.items()
        }
    return value


def _replace_str_tokens(text: str, tokens: Sequence[Tuple[str, str]]) -> str:
    """String-level token replacement for already-serialised JSON payloads.

    All tokens are plain ASCII identifiers / timestamps that never contain a
    JSON quote or backslash, so replacing them inside the serialised payload
    preserves valid JSON and is far cheaper than parse -> recursive replace ->
    dump for every replicated event.
    """

    out = text
    for old, new in tokens:
        if old:
            out = out.replace(old, new)
    return out


def _apply_replicated_terms_binding(
    payload: Dict[str, Any], replicated_terms: Dict[str, Any]
) -> None:
    """Rebind copied receipt payloads to the *replicated* contract terms.

    Template event payloads carry ``terms_digest`` (SHA-256 of the canonical
    execution-time terms) and ``terms_rules_count``.  Replication remaps
    account / credential tokens inside ``contract.terms_json``, so copying the
    template digest verbatim would describe different terms and the
    p2-settlement binding check would report ``terms_digest_mismatch``.
    Recompute the same fields from the replicated terms (same canonicalisation
    as ``ContractService._terms_digest``) for every receipt payload that has
    them (rule_executed, settled, defaulted).  A legacy payload without these
    keys is left untouched: no digest is fabricated for old archives.
    """

    if "terms_digest" in payload:
        digest = ContractService._terms_digest(replicated_terms)
        if not digest:
            raise RuntimeError("cannot compute terms_digest for replicated terms")
        payload["terms_digest"] = digest
    if "terms_rules_count" in payload:
        payload["terms_rules_count"] = ContractService._terms_rules_count(replicated_terms)


def _deal_times(i: int, total_deals: int) -> Tuple[datetime, datetime, datetime]:
    """Map deal index to creation / execution / news times across the horizon."""

    span_seconds = HORIZON_DAYS * 86400.0
    offset = span_seconds * ((i + 0.5) / max(total_deals, 1))
    t0 = HORIZON_BASE + timedelta(seconds=offset)
    return t0, t0 + timedelta(hours=1), t0 + timedelta(hours=2)


def _news_times(i: int, total_deals: int, extra_index: int, extra_total: int) -> datetime:
    """Times for the extra news events that fill the exact event budget."""

    if extra_total <= 0:
        return HORIZON_BASE
    # Spread extras over the last 10% of the deal horizon (still before the
    # blue-gold scenario dates and the reference clock).
    return HORIZON_BASE + timedelta(
        days=HORIZON_DAYS * (0.9 + 0.09 * ((extra_index + 0.5) / extra_total))
    )


def _account_plan(total_deals: int, n_accounts: int) -> Dict[str, Any]:
    """Payer/payee deal counts and closing balances for the replicated deals."""

    counts: List[int] = []
    for p in range(n_accounts):
        if p >= total_deals:
            counts.append(0)
        else:
            counts.append((total_deals - 1 - p) // n_accounts + 1)
    return {
        "counts": counts,
        "payer_cash": [3000.0 for _ in counts],
        "payee_cash": [7000.0 * n for n in counts],
    }


def _deal_tokens(
    tpl: Dict[str, Any],
    *,
    i: int,
    payer: str,
    payee: str,
    contract_id: str,
    settlement_id: str,
    credential_id: str,
    t0: datetime,
    t1: datetime,
    t2: datetime,
) -> List[Tuple[str, str]]:
    ids = tpl["ids"]
    raw = [
        (ids["contract_id"], contract_id),
        (ids["settlement_id"], settlement_id),
        (ids["credential_id"], credential_id),
        (ids["title"], f"bench deal {i}"),
        (ids["broadcast_id"], _det_uuid("news", i, "broadcast")),
        (ids["card_id"], _det_uuid("news", i, "card")),
        (ids["variant_id"], _det_uuid("news", i, "variant")),
        ("user:alice", payer),
        ("user:bob", payee),
        ("user:issuer", "user:issuer"),
        (TEMPLATE_T0, _iso(t0)),
        (TEMPLATE_T0[:-6] + "Z", _iso_z(t0)),
        (TEMPLATE_T1, _iso(t1)),
        (TEMPLATE_T1[:-6] + "Z", _iso_z(t1)),
        (TEMPLATE_T2, _iso(t2)),
        (TEMPLATE_T2[:-6] + "Z", _iso_z(t2)),
    ]
    # The tokens are distinct identifiers / timestamps (none is a substring of
    # another); keep the fixed order to avoid sorting 16 pairs per deal.
    return raw


def _replicate_deal_rows(
    tpl: Dict[str, Any],
    *,
    i: int,
    total_deals: int,
    payer: str,
    payee: str,
    n_payer_deals: int,
    payer_deal_index: int,
) -> Dict[str, List[tuple]]:
    """Return the ledger-consistent rows for one replicated deal.

    ``payer_deal_index`` is 0-based among this payer's deals.  The payer's
    opening funding is ``10000 + 7000 * (n_payer_deals - 1)``; before its k-th
    deal the real cash is therefore ``10000 + 7000 * (n_payer_deals - 1 - k)``.
    That value is written into the recorded condition/transfer evidence so the
    recorded read matches the actual running balance at execution time.
    """

    contract_id = _det_uuid("deal", i, "contract")
    settlement_id = _det_uuid("deal", i, "settlement")
    credential_id = f"right:slot:{i:06d}"
    t0, t1, t2 = _deal_times(i, total_deals)
    tokens = _deal_tokens(
        tpl,
        i=i,
        payer=payer,
        payee=payee,
        contract_id=contract_id,
        settlement_id=settlement_id,
        credential_id=credential_id,
        t0=t0,
        t1=t1,
        t2=t2,
    )
    balance_before = 10000.0 + 7000.0 * (max(n_payer_deals, 1) - 1 - payer_deal_index)

    ids = tpl["ids"]
    t0_in_map = {TEMPLATE_T0: _iso(t0), TEMPLATE_T0[:-6] + "Z": _iso_z(t0)}
    t1_in_map = {TEMPLATE_T1: _iso(t1), TEMPLATE_T1[:-6] + "Z": _iso_z(t1)}
    t2_in_map = {TEMPLATE_T2: _iso(t2), TEMPLATE_T2[:-6] + "Z": _iso_z(t2)}

    # --- contract row ------------------------------------------------------
    # Built before the events so copied receipt payloads can recompute their
    # terms_digest from the exact replicated terms body stored on the row.
    contract_row = dict(tpl["contract"])
    for key, value in list(contract_row.items()):
        if key == "contract_id":
            contract_row[key] = contract_id
        elif isinstance(value, str):
            contract_row[key] = _replace_tokens(value, tokens)
    replicated_terms = json.loads(contract_row["terms_json"])
    if not isinstance(replicated_terms, dict):
        raise RuntimeError("replicated contract terms_json is not an object")

    # --- events (5 contract events) ---------------------------------------
    event_rows: List[tuple] = []
    event_cols = list(tpl["contract_events"][0].keys())
    for j, template_event in enumerate(tpl["contract_events"]):
        occurred = t0_in_map.get(str(template_event["occurred_at"])) or t1_in_map.get(
            str(template_event["occurred_at"])
        )
        if occurred is None:
            raise RuntimeError(f"unexpected template event time: {template_event['occurred_at']}")
        ltype = str(template_event["event_type"]).upper()
        if "RULE_EXECUTED" in ltype:
            payload = json.loads(template_event["payload_json"])
            payload = _replace_tokens(payload, tokens)
            # Keep recorded reads consistent with the payer's running balance.
            payload["condition_evidence"]["reads"][0]["value"] = balance_before
            payload["condition_evidence"]["comparisons"][0]["left_value"] = balance_before
            availability = payload["transfer_evidence"].get("availability") or []
            for item in availability:
                if item.get("asset_type") == "CASH":
                    item["available"] = balance_before
                    item["ratio"] = balance_before / 7000.0
            _apply_replicated_terms_binding(payload, replicated_terms)
            payload_json = json.dumps(payload, ensure_ascii=False)
        elif any(tag in ltype for tag in ("SETTLED", "DEFAULTED")):
            # Manual-settlement / default receipts also bind to the clause
            # version; handle them if a future template includes such events.
            payload = json.loads(template_event["payload_json"])
            payload = _replace_tokens(payload, tokens)
            _apply_replicated_terms_binding(payload, replicated_terms)
            payload_json = json.dumps(payload, ensure_ascii=False)
        else:
            payload_json = _replace_str_tokens(template_event["payload_json"], tokens)
        actor_json = _replace_str_tokens(template_event["actor_json"] or "{}", tokens)
        row = {
            "event_id": _det_uuid("deal", i, "event", j),
            "event_type": template_event["event_type"],
            "occurred_at": occurred,
            "correlation_id": _det_uuid("deal", i, "corr", j),
            "causation_id": None,
            "payload_json": payload_json,
            "actor_json": actor_json,
            "actor_user_id": _replace_tokens(template_event["actor_user_id"], tokens),
            "actor_agent_id": template_event["actor_agent_id"],
            "contract_id": contract_id,
        }
        event_rows.append(tuple(row[col] for col in event_cols))

    # --- ledger rows (4: payer/payee cash, payer/payee right) --------------
    ledger_cols = list(tpl["ledger"][0].keys())
    ledger_rows: List[tuple] = []
    for k, template_entry in enumerate(tpl["ledger"]):
        account = str(template_entry["account_id"])
        if account == "user:alice":
            new_account = payer
        elif account == "user:bob":
            new_account = payee
        else:
            raise RuntimeError(f"unexpected template ledger account: {account}")
        symbol = str(template_entry["symbol"])
        new_symbol = credential_id if symbol == ids["credential_id"] else symbol
        row = {
            "entry_id": _det_uuid("deal", i, "ledger", k),
            "account_id": new_account,
            "asset_type": template_entry["asset_type"],
            "symbol": new_symbol,
            "delta": template_entry["delta"],
            "event_id": settlement_id,
            "created_at": _iso(t1),
        }
        ledger_rows.append(tuple(row[col] for col in ledger_cols))

    # --- rights row + right_events ----------------------------------------
    right_cols = list(tpl["right"].keys())
    right_row = {
        "credential_id": credential_id,
        "kind": tpl["right"]["kind"],
        "issuer_id": "user:issuer",
        "holder_id": payee,
        "subject_id": f"slot:{i:06d}",
        "expires_at": _iso(t0 + timedelta(days=365)),
        "version": 2,
        "status": "ACTIVE",
        "locked_by": None,
        "lock_expires_at": None,
        "used_at": None,
        "used_by": None,
        "metadata_json": "{}",
    }
    right_event_cols = list(tpl["right_events"][0].keys())
    right_event_rows = [
        {
            "event_id": f"issue:slot:{i:06d}",
            "credential_id": credential_id,
            "event_type": "ISSUED",
            "from_holder": None,
            "to_holder": payer,
            "holder_id": payer,
            "version": 1,
            "occurred_at": _iso(t0),
            "actor_id": "user:issuer",
            "payload_json": "{}",
        },
        {
            "event_id": f"{settlement_id}:RIGHT:{credential_id}",
            "credential_id": credential_id,
            "event_type": "TRANSFERRED",
            "from_holder": payer,
            "to_holder": payee,
            "holder_id": payer,
            "version": 2,
            "occurred_at": _iso(t1),
            "actor_id": payer,
            "payload_json": "{}",
        },
    ]

    return {
        "event_cols": event_cols,
        "contract_cols": list(tpl["contract"].keys()),
        "ledger_cols": ledger_cols,
        "right_cols": right_cols,
        "right_event_cols": right_event_cols,
        "events": event_rows,
        "contract": tuple(contract_row[col] for col in tpl["contract"].keys()),
        "ledger": ledger_rows,
        "right": tuple(right_row[col] for col in right_cols),
        "right_events": [tuple(row[col] for col in right_event_cols) for row in right_event_rows],
    }


def _replicate_news_row(
    tpl: Dict[str, Any],
    *,
    index: int,
    occurred_at: datetime,
) -> tuple:
    """One background ``news.broadcasted`` event with fresh ids."""

    template_event = tpl["news_event"]
    ids = tpl["ids"]
    tpl_payload = tpl["news_payload"]
    new_payload = dict(tpl_payload)
    new_payload["broadcast_id"] = _det_uuid("news", index, "broadcast")
    new_payload["card_id"] = _det_uuid("news", index, "card")
    new_payload["variant_id"] = _det_uuid("news", index, "variant")
    new_payload["broadcasted_at"] = _iso_z(occurred_at)
    cols = list(template_event.keys())
    row = {
        "event_id": _det_uuid("news", index, "event"),
        "event_type": template_event["event_type"],
        "occurred_at": _iso(occurred_at),
        "correlation_id": _det_uuid("news", index, "corr"),
        "causation_id": None,
        "payload_json": json.dumps(new_payload, ensure_ascii=False),
        "actor_json": template_event["actor_json"],
        "actor_user_id": template_event["actor_user_id"],
        "actor_agent_id": template_event["actor_agent_id"],
        "contract_id": None,
    }
    return tuple(row[col] for col in cols)


# ---------------------------------------------------------------------------
# Bulk insertion
# ---------------------------------------------------------------------------

_INSERT_SQL = {
    "events": "INSERT INTO events(event_id, event_type, occurred_at, correlation_id, causation_id, "
    "payload_json, actor_json, actor_user_id, actor_agent_id, contract_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
    "contracts": "INSERT INTO contracts(contract_id, kind, title, terms_json, status, created_at, "
    "updated_at, parties_json, required_signers_json, participation_mode, has_rules, "
    "trigger_policy_json, rule_state_json, signed_parties_json, invited_parties_json, signed_at, "
    "signed_by, creator_id, invited_by, invited_at, status_changed_at, activated_at, scheduler_order) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
    "ledger_entries": "INSERT INTO ledger_entries(entry_id, account_id, asset_type, symbol, delta, "
    "event_id, created_at) VALUES (?,?,?,?,?,?,?)",
    "rights": "INSERT INTO rights(credential_id, kind, issuer_id, holder_id, subject_id, expires_at, "
    "version, status, locked_by, lock_expires_at, used_at, used_by, metadata_json) "
    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
    "right_events": "INSERT INTO right_events(event_id, credential_id, event_type, from_holder, "
    "to_holder, holder_id, version, occurred_at, actor_id, payload_json) "
    "VALUES (?,?,?,?,?,?,?,?,?,?)",
}


def _flush_chunk(
    conn: Any,
    chunk: Dict[str, List[tuple]],
    *,
    contract_cols: Sequence[str],
    event_cols: Sequence[str],
    ledger_cols: Sequence[str],
    right_cols: Sequence[str],
    right_event_cols: Sequence[str],
) -> None:
    if chunk["contracts"]:
        conn.executemany(_INSERT_SQL["contracts"], chunk["contracts"])
    if chunk["events"]:
        conn.executemany(_INSERT_SQL["events"], chunk["events"])
    if chunk["ledger"]:
        conn.executemany(_INSERT_SQL["ledger_entries"], chunk["ledger"])
    if chunk["rights"]:
        conn.executemany(_INSERT_SQL["rights"], chunk["rights"])
    if chunk["right_events"]:
        conn.executemany(_INSERT_SQL["right_events"], chunk["right_events"])


def _insert_replicated_deals(
    tpl: Dict[str, Any],
    deals: Iterable[Dict[str, Any]],
    *,
    total_deals: int,
    extra_news: int = 0,
    chunk_size: int = 1000,
) -> Dict[str, int]:
    """Insert replicated deals + filler news in one transaction (chunked)."""

    conn = get_connection()
    chunk: Dict[str, List[tuple]] = {
        "contracts": [],
        "events": [],
        "ledger": [],
        "rights": [],
        "right_events": [],
    }
    cols: Dict[str, Sequence[str]] = {}
    counts = {"contracts": 0, "events": 0, "ledger": 0, "rights": 0, "right_events": 0}
    inserted_deals = 0

    def _flush() -> None:
        if not chunk["events"] and not chunk["contracts"]:
            return
        _flush_chunk(
            conn,
            chunk,
            contract_cols=cols["contracts"],
            event_cols=cols["events"],
            ledger_cols=cols["ledger"],
            right_cols=cols["rights"],
            right_event_cols=cols["right_events"],
        )
        for key in chunk:
            counts[key] += len(chunk[key])
            chunk[key] = []

    with conn:
        for deal in deals:
            rows = _replicate_deal_rows(
                tpl,
                i=deal["i"],
                total_deals=total_deals,
                payer=deal["payer"],
                payee=deal["payee"],
                n_payer_deals=deal["n_payer_deals"],
                payer_deal_index=deal["payer_deal_index"],
            )
            if not cols:
                cols.update(
                    {
                        "contracts": rows["contract_cols"],
                        "events": rows["event_cols"],
                        "ledger": rows["ledger_cols"],
                        "rights": rows["right_cols"],
                        "right_events": rows["right_event_cols"],
                    }
                )
            chunk["contracts"].append(rows["contract"])
            chunk["events"].extend(rows["events"])
            # One background news.broadcasted event per replicated deal.
            chunk["events"].append(
                _replicate_news_row(
                    tpl,
                    index=deal["i"],
                    occurred_at=_deal_times(deal["i"], total_deals)[2],
                )
            )
            chunk["ledger"].extend(rows["ledger"])
            chunk["rights"].append(rows["right"])
            chunk["right_events"].extend(rows["right_events"])
            inserted_deals += 1
            if inserted_deals % chunk_size == 0:
                _flush()
        _flush()

        # Filler background news events so the events table hits the exact
        # budget.  They have no economic effect and are never read by the
        # explanation service (only exposed to the benchmark's event scan).
        if extra_news:
            if not cols:
                template_rows = _replicate_deal_rows(
                    tpl,
                    i=0,
                    total_deals=1,
                    payer="user:payer:00",
                    payee="user:payee:00",
                    n_payer_deals=1,
                    payer_deal_index=0,
                )
                cols["events"] = template_rows["event_cols"]
            news_tuples = []
            for j in range(extra_news):
                at = _news_times(0, total_deals, j, extra_news)
                news_tuples.append(_replicate_news_row(tpl, index=total_deals + j, occurred_at=at))
            conn.executemany(_INSERT_SQL["events"], news_tuples)
            counts["events"] += len(news_tuples)
            counts["contracts"] += 0
    return counts


# ---------------------------------------------------------------------------
# Blue-gold scenario and live contracts (real services)
# ---------------------------------------------------------------------------


def _run_bluegold() -> Dict[str, Any]:
    """Run one real blue-gold replay (same shape as test_economic_explainability)."""

    scenario = bluegold_module.BlueGoldScenarioService()
    contracts = ContractService(SqliteEventStore())
    set_clock(BLUEGOLD_D1)
    start_state = scenario.start(
        now=BLUEGOLD_D1,
        external_outcome="B",
        customer_offer=bluegold_module.DEFAULT_CUSTOMER_OFFER,
    )
    info_id = start_state["contracts"]["info"]
    contracts.sign_contract(contract_id=info_id, signer="user:bluegold")
    contracts.activate_contract(contract_id=info_id, actor_id="user:bluegold")
    contracts.run_rules(contract_id=info_id, actor_id="user:bluegold")
    set_clock(BLUEGOLD_D2_12)
    resolved = scenario.resolve_external(now=BLUEGOLD_D2_12)
    set_clock(BLUEGOLD_D2_15)
    for key in ("repayment", "closing"):
        cid = resolved["contracts"].get(key)
        if cid:
            contracts.sign_contract(contract_id=cid, signer="user:bluegold")
            contracts.activate_contract(contract_id=cid, actor_id="user:bluegold")
    closing_id = resolved["contracts"].get("closing")
    if closing_id:
        contracts.run_rules(contract_id=closing_id, actor_id="user:bluegold")
    set_clock(BLUEGOLD_D3_12)
    final = scenario.next_day(now=BLUEGOLD_D3_12)
    return {"start": start_state, "resolved": resolved, "final": final}


def _create_live_contracts(service: ContractService, payer: str, payee: str) -> List[str]:
    """Create ACTIVE interval-rule contracts so pending control is exercised."""

    ids: List[str] = []
    for k in range(LIVE_CONTRACT_COUNT):
        rule = {
            "rule_id": f"live_{k}",
            "schedule": {
                "type": "interval",
                "interval_seconds": 3600,
                "max_runs": 3,
                "first_run": "immediate",
            },
            "condition": True,
            "actions": {
                "transfers": [
                    {
                        "from": payer,
                        "to": payee,
                        "asset_type": "CASH",
                        "symbol": "CASH",
                        "quantity": LIVE_CASH,
                    }
                ]
            },
        }
        cid = service.create_contract(
            kind="RULES",
            title=f"bench live contract {k}",
            terms={"rules": [rule]},
            parties=[payer, payee],
            required_signers=[payer, payee],
            actor_id=payer,
        )
        service.sign_contract(contract_id=cid, signer=payer)
        service.sign_contract(contract_id=cid, signer=payee)
        service.activate_contract(contract_id=cid, actor_id=payer)
        service.run_rules(contract_id=cid, actor_id=payer)
        ids.append(cid)
    return ids


# ---------------------------------------------------------------------------
# Room builders
# ---------------------------------------------------------------------------


def _event_composition(conn: Any) -> Dict[str, int]:
    return {
        str(row["event_type"]): int(row["c"])
        for row in conn.execute("SELECT event_type, COUNT(*) AS c FROM events GROUP BY event_type")
    }


def _table_counts(base_dir: str | Path, room: str) -> Dict[str, int]:
    path = _assert_isolated(base_dir, room)
    raw = sqlite3.connect(str(path))
    try:
        names = [
            str(r[0])
            for r in raw.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {name: int(raw.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]) for name in names}
    finally:
        raw.close()


def _db_sizes(base_dir: str | Path, room: str) -> Dict[str, Any]:
    path = _assert_isolated(base_dir, room)
    raw = sqlite3.connect(str(path))
    try:
        raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        raw.close()
    main = path.stat().st_size if path.exists() else 0
    wal = path.with_name(path.name + "-wal")
    shm = path.with_name(path.name + "-shm")
    wal_bytes = wal.stat().st_size if wal.exists() else 0
    shm_bytes = shm.stat().st_size if shm.exists() else 0
    return {
        "db_bytes": main,
        "wal_bytes": wal_bytes,
        "shm_bytes": shm_bytes,
        "total_bytes": main + wal_bytes + shm_bytes,
    }


def _verify_account_cash(conn: Any, expected: Dict[str, Tuple[float, float]]) -> Dict[str, Any]:
    """Assert closing cash == implied opening + ledger cash delta for accounts."""

    # One scan over accounts and one scan over ledger_entries; a LEFT JOIN on
    # the unindexed ledger_entries(account_id) would be O(accounts x ledger)
    # at 100k and would dominate fixture construction time.
    cash_by_id = {
        str(r["account_id"]): float(r["cash"])
        for r in conn.execute("SELECT account_id, cash FROM accounts").fetchall()
    }
    delta_by_id = {
        str(r["account_id"]): float(r["delta_sum"])
        for r in conn.execute(
            "SELECT account_id, COALESCE(SUM(delta), 0.0) AS delta_sum FROM ledger_entries "
            "WHERE asset_type = 'CASH' GROUP BY account_id"
        ).fetchall()
    }
    checked = 0
    max_abs_error = 0.0
    for account, (expected_cash, expected_opening) in expected.items():
        if account not in cash_by_id:
            raise AssertionError(f"account missing: {account}")
        cash = cash_by_id[account]
        delta_sum = delta_by_id.get(account, 0.0)
        error = abs(cash - (expected_opening + delta_sum))
        max_abs_error = max(max_abs_error, error)
        if error > 1e-6:
            raise AssertionError(
                f"cash identity failed for {account}: cash={cash} opening={expected_opening} delta_sum={delta_sum}"
            )
        if abs(cash - expected_cash) > 1e-6:
            raise AssertionError(f"unexpected closing cash for {account}: {cash} != {expected_cash}")
        checked += 1
    return {"accounts_checked": checked, "max_abs_error": max_abs_error}


def _assert_event_budget(conn: Any, target_events: int, actual_events: int) -> None:
    if actual_events != target_events:
        raise AssertionError(f"event budget mismatch: {actual_events} != {target_events}")


def build_benchmark_room(base_dir: str | Path, room: str, target_events: int) -> Dict[str, Any]:
    """Build one isolated room with exactly ``target_events`` events.

    Must be called inside :func:`isolated_env` (the room path is already
    patched and the clock is under the caller's control).
    """

    if target_events < 400:
        raise ValueError("target_events must be >= 400 for the live + bluegold base")
    tpl = _template_data(base_dir)
    base = Path(base_dir).resolve()
    _assert_isolated(base, room)
    t_start = time.perf_counter()
    init_schema()

    # 1. Real blue-gold scenario (public history / role review / real news).
    _run_bluegold()
    set_clock(REFERENCE_NOW)
    conn = get_connection()
    bg_events = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
    bg_contracts = int(conn.execute("SELECT COUNT(*) FROM contracts").fetchone()[0])

    # 2. Decide the deal budget before account funding.  Each replicated deal
    #    contributes 5 contract events + 1 background news event; live
    #    contracts contribute 5 events each.
    live_events = LIVE_CONTRACT_COUNT * LIVE_EVENTS_PER_CONTRACT
    remaining = target_events - (bg_events + live_events)
    if remaining < 0:
        raise ValueError(f"target_events={target_events} smaller than fixed base events")
    events_per_deal = len(tpl["contract_events"]) + 1  # 5 + 1 news
    total_deals = remaining // events_per_deal
    extra_news = remaining - total_deals * events_per_deal
    if total_deals < 1:
        raise ValueError("target_events too small for at least one deal")
    plan = _account_plan(total_deals, N_ACCOUNTS)

    # 3. Fund accounts ONLY through create_account; no direct balance writes.
    #    Closing cash is chosen so that implied opening + ledger deltas equals
    #    closing for every account (asserted below).  Live contracts later
    #    move 100 per execution from payer0 to payee0.
    # One outer transaction batches the 201 real create_account() calls; the
    # helper still runs unchanged (its inner ``with conn`` sees the outer
    # transaction) and the batch commits atomically at the end of the block.
    with db_module.transaction():
        for p in range(N_ACCOUNTS):
            create_account(f"user:payer:{p:02d}", owner_type="user", initial_cash=plan["payer_cash"][p])
            create_account(f"user:payee:{p:02d}", owner_type="user", initial_cash=plan["payee_cash"][p])
        create_account("user:issuer", owner_type="user", initial_cash=0.0)

    # 4. Real ACTIVE contracts with pending interval rules (control path).
    set_clock(LIVE_AT)
    service = ContractService(SqliteEventStore())
    live_ids = _create_live_contracts(service, "user:payer:00", "user:payee:00")
    set_clock(REFERENCE_NOW)
    after_live_events = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
    if after_live_events != bg_events + live_events:
        raise AssertionError(
            f"live contract events mismatch: expected {bg_events + live_events}, got {after_live_events}"
        )

    # 5. Replicated deals: payer/payee rotate over 100 accounts.  The k-th
    #    deal of payer p is at global index p + k*N_ACCOUNTS.
    def _deals() -> Iterable[Dict[str, Any]]:
        for i in range(total_deals):
            p = i % N_ACCOUNTS
            k = i // N_ACCOUNTS
            yield {
                "i": i,
                "payer": f"user:payer:{p:02d}",
                "payee": f"user:payee:{p:02d}",
                "n_payer_deals": plan["counts"][p],
                "payer_deal_index": k,
            }

    inserted = _insert_replicated_deals(
        tpl, _deals(), total_deals=total_deals, extra_news=extra_news
    )

    # 6. Verify event budget, ledger/right linkage and cash identity.
    event_count = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
    _assert_event_budget(conn, target_events, event_count)
    comp = _event_composition(conn)
    ledger_count = int(conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0])
    right_event_count = int(conn.execute("SELECT COUNT(*) FROM right_events").fetchone()[0])
    rights_count = int(conn.execute("SELECT COUNT(*) FROM rights").fetchone()[0])
    contract_count = int(conn.execute("SELECT COUNT(*) FROM contracts").fetchone()[0])

    expected_cash: Dict[str, Tuple[float, float]] = {}
    for p in range(N_ACCOUNTS):
        n = plan["counts"][p]
        if n <= 0:
            expected_cash[f"user:payer:{p:02d}"] = (3000.0, 3000.0)
            expected_cash[f"user:payee:{p:02d}"] = (0.0, 0.0)
            continue
        live_cash = (LIVE_CASH * LIVE_CONTRACT_COUNT) if p == 0 else 0.0
        expected_cash[f"user:payer:{p:02d}"] = (
            3000.0 - live_cash,
            10000.0 + 7000.0 * (n - 1),
        )
        expected_cash[f"user:payee:{p:02d}"] = (
            7000.0 * n + live_cash,
            0.0,
        )
    cash_check = _verify_account_cash(conn, expected_cash)

    # Structural assertions: all replicated contracts SETTLED, live ACTIVE,
    # blue-gold SETTLED; ledger rows link to rule-executed settlement ids.
    status_counts = {
        str(row["status"]): int(row["c"]) for row in conn.execute("SELECT status, COUNT(*) AS c FROM contracts GROUP BY status")
    }
    if status_counts.get("ACTIVE") != LIVE_CONTRACT_COUNT:
        raise AssertionError(f"expected {LIVE_CONTRACT_COUNT} ACTIVE live contracts, got {status_counts}")
    if status_counts.get("SETTLED") != contract_count - LIVE_CONTRACT_COUNT:
        raise AssertionError(f"unexpected contract statuses: {status_counts}")
    # Materialise the set of settlement ids once (the IN subquery is built as
    # an ephemeral index); a correlated EXISTS would be O(ledger x events).
    linked = conn.execute(
        "SELECT COUNT(*) FROM ledger_entries WHERE event_id IN ("
        "SELECT json_extract(payload_json, '$.settlement_event_id') FROM events "
        "WHERE event_type LIKE '%RULE_EXECUTED%' "
        "AND json_extract(payload_json, '$.settlement_event_id') IS NOT NULL)"
    ).fetchone()[0]
    if int(linked) != ledger_count:
        raise AssertionError(f"ledger rows without a rule-executed settlement link: {ledger_count - int(linked)}")

    # 7. Pick the measured deal: payer0's last deal (its recorded read is 10000.0).
    measured_i = (total_deals - 1) // N_ACCOUNTS * N_ACCOUNTS
    measured_contract = _det_uuid("deal", measured_i, "contract")
    measured_settlement = _det_uuid("deal", measured_i, "settlement")
    measured_credential = f"right:slot:{measured_i:06d}"
    measured_t0, measured_t1, measured_t2 = _deal_times(measured_i, total_deals)
    n_payer0 = plan["counts"][0]
    window_deals = [
        i for i in range(0, total_deals, N_ACCOUNTS)
        if datetime.fromisoformat(WINDOW_FROM) <= _deal_times(i, total_deals)[0] <= datetime.fromisoformat(WINDOW_TO)
    ]

    build_seconds = time.perf_counter() - t_start
    return {
        "room": room,
        "target_events": target_events,
        "event_count": event_count,
        "ledger_count": ledger_count,
        "rights_count": rights_count,
        "right_event_count": right_event_count,
        "contract_count": contract_count,
        "account_count": int(conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]),
        "bluegold_event_count": bg_events,
        "bluegold_contract_count": bg_contracts,
        "live_contract_count": LIVE_CONTRACT_COUNT,
        "live_contract_ids": live_ids,
        "deal_count": total_deals,
        "extra_news": extra_news,
        "composition": comp,
        "settled_contracts": status_counts.get("SETTLED", 0),
        "active_contracts": status_counts.get("ACTIVE", 0),
        "measured": {
            "payer": "user:payer:00",
            "payee": "user:payee:00",
            "observer": "user:payer:00",
            "contract_id": measured_contract,
            "settlement_event_id": measured_settlement,
            "credential_id": measured_credential,
            "rule_id": "r1",
            "deal_index": measured_i,
            "created_at": _iso(measured_t0),
            "executed_at": _iso(measured_t1),
            "n_payer_deals": n_payer0,
            "expected_opening_cash": 10000.0 + 7000.0 * (n_payer0 - 1),
            "expected_closing_cash": 3000.0 - LIVE_CASH * LIVE_CONTRACT_COUNT,
            "expected_entries_full": 2 * n_payer0 + LIVE_CONTRACT_COUNT,
            "expected_pending_rules": LIVE_CONTRACT_COUNT,
            "window_from": WINDOW_FROM,
            "window_to": WINDOW_TO,
            "window_deals": len(window_deals),
            "expected_window_entries": 2 * len(window_deals),
            "expected_rights_credentials": n_payer0,
        },
        "live_contract_measured": live_ids[0],
        "bluegold_actor": {
            "role": "bank",
            "observer": str(bluegold_module.ACTORS.get("bank")),
        },
        "invariants": {
            "cash_identity": cash_check,
            "ledger_linked_to_rule_events": int(linked),
            "event_budget_exact": True,
            "ledger_rows_per_deal": 4,
            "right_events_per_deal": 2,
        },
        "build_seconds": build_seconds,
        "inserted": inserted,
        "table_counts": _table_counts(base_dir, room),
        "db_sizes": _db_sizes(base_dir, room),
        "explanation_indexes": sorted(
            str(row["name"])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND ("
                "name = 'idx_events_settlement_event_id' "
                "OR name LIKE 'idx_right_events_%' "
                "OR name LIKE 'idx_contracts_party_json_%')"
            )
        ),
    }


def build_hub_room(base_dir: str | Path, room: str, deal_count: int) -> Dict[str, Any]:
    """Small hub-account room used to expose the O(flows × entries) sort path.

    One payer (``user:hub``) owns every deal; each deal has its own flow, so
    ``explain_account_period`` must sort F = deal_count flows against N = 2F
    entries.  No blue-gold/live contracts are included so the measurement is
    dominated by the account-period flow path rather than scenario reads.
    """

    tpl = _template_data(base_dir)
    _assert_isolated(base_dir, room)
    t_start = time.perf_counter()
    init_schema()
    with db_module.transaction():
        create_account("user:hub", owner_type="user", initial_cash=3000.0)
        create_account("user:payee:00", owner_type="user", initial_cash=7000.0 * deal_count)
        create_account("user:issuer", owner_type="user", initial_cash=0.0)

    def _deals() -> Iterable[Dict[str, Any]]:
        for i in range(deal_count):
            yield {
                "i": i,
                "payer": "user:hub",
                "payee": "user:payee:00",
                "n_payer_deals": deal_count,
                "payer_deal_index": i,
            }

    inserted = _insert_replicated_deals(tpl, _deals(), total_deals=deal_count)
    conn = get_connection()
    event_count = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
    ledger_count = int(conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0])
    cash_check = _verify_account_cash(
        conn,
        {
            "user:hub": (3000.0, 10000.0 + 7000.0 * (deal_count - 1)),
            "user:payee:00": (7000.0 * deal_count, 0.0),
            "user:issuer": (0.0, 0.0),
        },
    )
    return {
        "room": room,
        "deal_count": deal_count,
        "event_count": event_count,
        "ledger_count": ledger_count,
        "contract_count": int(conn.execute("SELECT COUNT(*) FROM contracts").fetchone()[0]),
        "flows": deal_count,
        "entries": 2 * deal_count,
        "expected_opening_cash": 10000.0 + 7000.0 * (deal_count - 1),
        "expected_closing_cash": 3000.0,
        "invariants": {"cash_identity": cash_check, "event_budget_exact": event_count == 6 * deal_count},
        "build_seconds": time.perf_counter() - t_start,
        "table_counts": _table_counts(base_dir, room),
        "inserted": inserted,
    }


# ---------------------------------------------------------------------------
# Fingerprint (read-only proof)
# ---------------------------------------------------------------------------


def _room_db_path(base_dir: str | Path, room: str) -> Path:
    return _assert_isolated(base_dir, room)


def fingerprint_room(base_dir: str | Path, room: str, *, deep: bool = False) -> Dict[str, Any]:
    """Logical fingerprint of a room, read through a fresh sqlite connection.

    ``deep=True`` hashes the ordered contents of events/ledger/rights/rights
    events/contracts/accounts/game_meta (used by the smoke test).  The shallow
    form is cheap at 100k and combines counts, balances, statuses, state hash,
    events payload byte sum, ``total_changes`` and ``PRAGMA data_version``.
    """

    path = _room_db_path(base_dir, room)
    raw = sqlite3.connect(str(path))
    raw.row_factory = sqlite3.Row
    try:
        tables = [
            str(r[0])
            for r in raw.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        counts = {name: int(raw.execute(f'SELECT COUNT(*) AS c FROM "{name}"').fetchone()["c"]) for name in tables}
        accounts = [
            [str(r["account_id"]), float(r["cash"]), str(r["status"]), float(r["total_valuation"])]
            for r in raw.execute(
                "SELECT account_id, cash, status, total_valuation FROM accounts ORDER BY account_id"
            )
        ]
        contracts = [
            [str(r["contract_id"]), str(r["status"]), str(r["rule_state_json"]), str(r["updated_at"])]
            for r in raw.execute(
                "SELECT contract_id, status, rule_state_json, updated_at FROM contracts ORDER BY contract_id"
            )
        ]
        rights = [
            [str(r["credential_id"]), str(r["holder_id"]), str(r["status"]), int(r["version"]), r["expires_at"]]
            for r in raw.execute(
                "SELECT credential_id, holder_id, status, version, expires_at FROM rights ORDER BY credential_id"
            )
        ]
        game_meta = [
            [str(r["key"]), hashlib.sha256(str(r["value"]).encode("utf-8")).hexdigest()]
            for r in raw.execute("SELECT key, value FROM game_meta ORDER BY key")
        ]
        events_signature = [
            int(r["c"]),
            int(r["payload_bytes"]),
            int(r["max_rowid"] or 0),
        ] if (r := raw.execute(
            "SELECT COUNT(*) AS c, COALESCE(SUM(LENGTH(payload_json)), 0) AS payload_bytes, MAX(rowid) AS max_rowid FROM events"
        ).fetchone()) else [0, 0, 0]
        ledger_signature = [
            int(r["c"]),
            round(float(r["delta_sum"]), 6),
            int(r["max_rowid"] or 0),
        ] if (r := raw.execute(
            "SELECT COUNT(*) AS c, COALESCE(SUM(delta), 0) AS delta_sum, MAX(rowid) AS max_rowid FROM ledger_entries"
        ).fetchone()) else [0, 0, 0]
        total_changes = int(raw.total_changes)
        data_version = int(raw.execute("PRAGMA data_version").fetchone()[0])
        shallow = {
            "counts": counts,
            "accounts": accounts,
            "contracts": contracts,
            "rights": rights,
            "game_meta": game_meta,
            "events_signature": events_signature,
            "ledger_signature": ledger_signature,
            "total_changes": total_changes,
        }
        if not deep:
            return shallow

        def _dump(table: str, order: str) -> str:
            hasher = hashlib.sha256()
            for row in raw.execute(f'SELECT * FROM "{table}" ORDER BY {order}'):
                hasher.update(json.dumps(list(tuple(row)), ensure_ascii=False, default=str).encode("utf-8"))
                hasher.update(b"\n")
            return hasher.hexdigest()

        shallow["deep_hashes"] = {
            "events": _dump("events", "rowid"),
            "ledger_entries": _dump("ledger_entries", "rowid"),
            "rights": _dump("rights", "credential_id"),
            "right_events": _dump("right_events", "rowid"),
            "contracts": _dump("contracts", "contract_id"),
            "accounts": _dump("accounts", "account_id"),
            "game_meta": _dump("game_meta", "key"),
        }
        # data_version is per-connection; recompute it after the dumps.
        shallow["data_version"] = int(raw.execute("PRAGMA data_version").fetchone()[0])
        return shallow
    finally:
        raw.close()


def read_only_state(base_dir: str | Path, room: str, *, deep: bool = False) -> Dict[str, Any]:
    """Fingerprint plus the room's main connection write counter / data_version."""

    fp = fingerprint_room(base_dir, room, deep=deep)
    conn = get_connection()
    fp["main_total_changes"] = int(conn.total_changes)
    fp["main_data_version"] = int(conn.execute("PRAGMA data_version").fetchone()[0])
    return fp


def _assert_read_only(before: Dict[str, Any], after: Dict[str, Any], label: str) -> None:
    if before != after:
        diff = sorted(
            key for key in set(before) | set(after) if before.get(key) != after.get(key)
        )
        raise AssertionError(f"read-only violation after {label}: changed keys={diff}")


# ---------------------------------------------------------------------------
# Counting instrumentation
# ---------------------------------------------------------------------------

_ORIGINAL_GET_CONNECTION = db_module.get_connection


class _ExecStats:
    def __init__(self) -> None:
        self.rows_fetched = 0
        self.records: List[Dict[str, Any]] = []
        self.trace_sqls: List[str] = []
        self.trace_selects = 0
        self.trace_all = 0

    def new_record(self, sql: Any, params: Any) -> Dict[str, Any]:
        record = {
            "sql": _norm_sql(sql),
            "params": params,
            "rows_fetched": 0,
        }
        self.records.append(record)
        return record


class _CountingCursor:
    def __init__(self, cur: Any, stats: _ExecStats, record: Optional[Dict[str, Any]] = None) -> None:
        self._cur = cur
        self._stats = stats
        self._record = record

    def execute(self, sql: Any, params: Any = ()) -> "_CountingCursor":
        record = self._stats.new_record(sql, params)
        self._record = record
        self._cur.execute(sql, params)
        return self

    def executemany(self, sql: Any, seq: Any) -> "_CountingCursor":
        record = self._stats.new_record(sql, seq)
        self._record = record
        self._cur.executemany(sql, seq)
        return self

    def fetchall(self) -> List[Any]:
        rows = self._cur.fetchall()
        self._count(len(rows))
        return rows

    def fetchone(self) -> Any:
        row = self._cur.fetchone()
        if row is not None:
            self._count(1)
        return row

    def fetchmany(self, size: int = 1) -> List[Any]:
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
        record = self._stats.new_record(sql, params)
        return _CountingCursor(self._conn.execute(sql, params), self._stats, record)

    def executemany(self, sql: Any, seq: Any) -> _CountingCursor:
        record = self._stats.new_record(sql, seq)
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
def _instrumented_connection_stats():
    """Patch every ifrontier module's get_connection to a counting proxy."""

    stats = _ExecStats()
    originals: Dict[Any, Any] = {}

    def _wrapped():
        return _CountingConnection(_ORIGINAL_GET_CONNECTION(), stats)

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


def _raw_sqlite_connection() -> Any:
    conn = _ORIGINAL_GET_CONNECTION()
    raw = conn._conn if hasattr(conn, "_conn") else conn
    while hasattr(raw, "_conn") and not isinstance(raw, sqlite3.Connection):
        raw = raw._conn
    return raw


def _quote_table(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _explain_plan(raw: Any, sql: str, params: Any) -> List[str]:
    try:
        rows = raw.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    except Exception:
        return []
    out: List[str] = []
    for row in rows:
        try:
            out.append(str(row[-1]))
        except Exception:
            out.append(str(tuple(row)))
    return out


def _is_select(sql: str) -> bool:
    upper = sql.lstrip().upper()
    return upper.startswith("SELECT") or upper.startswith("WITH")


def run_stats(
    base_dir: str | Path,
    room: str,
    fn: Callable[[], Any],
    *,
    table_counts: Optional[Dict[str, int]] = None,
    memory_mode: str = "rss",
) -> Dict[str, Any]:
    """One instrumented run: SQL trace + rows fetched + query-plan scan estimate.

    ``memory_mode='rss'`` samples the process working set every ~10 ms (cheap,
    ~1-2% overhead).  ``'tracemalloc'`` measures the Python allocation peak
    precisely but slows the query ~3-4x; use it only for targeted checks.
    """

    if table_counts is None:
        table_counts = _table_counts(base_dir, room)
    raw = _raw_sqlite_connection()
    stats = _ExecStats()

    def _trace(sql: str) -> None:
        stats.trace_all += 1
        if _is_select(str(sql)):
            stats.trace_selects += 1
            stats.trace_sqls.append(_norm_sql(sql))

    raw.set_trace_callback(_trace)
    use_tracemalloc = memory_mode == "tracemalloc"
    sampler: Optional[_RssSampler] = None
    if use_tracemalloc:
        tracemalloc.start()
    else:
        sampler = _RssSampler()
        sampler.start()
    t0 = time.perf_counter()
    error: Optional[BaseException] = None
    eager = None
    peak_bytes = 0
    try:
        with _instrumented_connection_stats() as istats:
            # The proxy stats object is separate from the trace object; copy
            # trace counters into it at the end.
            eager = istats
            fn()
        if use_tracemalloc:
            peak_bytes = tracemalloc.get_traced_memory()[1]
        else:
            peak_bytes = sampler.stop() if sampler is not None else 0
    except BaseException as exc:  # pragma: no cover - surfaced to CLI
        error = exc
    finally:
        elapsed = time.perf_counter() - t0
        if use_tracemalloc:
            tracemalloc.stop()
        elif sampler is not None:
            peak_bytes = max(peak_bytes, sampler.stop())
        raw.set_trace_callback(None)

    if error is not None:
        raise error
    assert eager is not None
    stats.records = eager.records
    stats.rows_fetched = eager.rows_fetched
    stats.trace_sqls = stats.trace_sqls

    # EXPLAIN QUERY PLAN for each distinct SELECT (after instrumentation is
    # removed so planning work is not counted as part of the query).
    plan_cache: Dict[Tuple[str, str], List[str]] = {}
    breakdown: Dict[str, Dict[str, Any]] = {}
    full_scan_tables: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"scans": 0, "table_rows": 0, "rows_examined_est": 0}
    )
    rows_examined_est = 0
    plan_errors = 0
    select_exec_records = 0
    for record in stats.records:
        sql = record["sql"]
        if not _is_select(sql):
            continue
        select_exec_records += 1
        params = record["params"]
        try:
            pkey = (sql, json.dumps(params, ensure_ascii=False, default=str, sort_keys=True))
        except Exception:
            pkey = (sql, repr(params))
        scanned = plan_cache.get(pkey)
        if scanned is None:
            plan = _explain_plan(raw, sql, params)
            if not plan and "?" in sql:
                plan_errors += 1
            scanned = []
            for detail in plan:
                upper_detail = detail.upper()
                match = re.match(r"^(SCAN|SEARCH)\s+([A-Za-z_][A-Za-z0-9_]*)", detail)
                if not match:
                    continue
                kind, table = match.group(1), match.group(2)
                if kind == "SCAN" and "USING INDEX" not in upper_detail and table in table_counts:
                    scanned.append(table)
            plan_cache[pkey] = scanned
        # A full table SCAN already reads the whole table; do not double count
        # the returned rows.  Index-only lookups are charged the fetched rows.
        scan_rows = sum(int(table_counts[t]) for t in scanned)
        estimate = max(scan_rows, int(record["rows_fetched"])) if scanned else int(record["rows_fetched"])
        record["full_scan_tables"] = scanned
        record["rows_examined_est"] = estimate
        rows_examined_est += estimate
        for table in scanned:
            bucket = full_scan_tables[table]
            bucket["scans"] += 1
            bucket["table_rows"] = int(table_counts[table])
            bucket["rows_examined_est"] += int(table_counts[table])
        key = sql[:220]
        item = breakdown.setdefault(
            key,
            {
                "sql": sql,
                "calls": 0,
                "rows_fetched": 0,
                "rows_examined_est": 0,
                "full_scan_tables": Counter(),
            },
        )
        item["calls"] += 1
        item["rows_fetched"] += int(record["rows_fetched"])
        item["rows_examined_est"] += estimate
        for table in scanned:
            item["full_scan_tables"][table] += 1

    top_sql = sorted(
        breakdown.values(),
        key=lambda item: (item["rows_examined_est"], item["calls"]),
        reverse=True,
    )[:12]
    for item in top_sql:
        item["full_scan_tables"] = dict(item["full_scan_tables"])

    return {
        "sql_selects": int(stats.trace_selects),
        "sql_all_statements": int(stats.trace_all),
        "proxy_select_execs": select_exec_records,
        "unproxied_selects": max(0, int(stats.trace_selects) - select_exec_records),
        "plan_errors": plan_errors,
        "rows_fetched": int(stats.rows_fetched),
        "rows_examined_est": int(rows_examined_est),
        "full_scan_tables": {
            table: {k: int(v) for k, v in bucket.items()}
            for table, bucket in sorted(full_scan_tables.items())
        },
        "top_sql": top_sql,
        "memory_mode": "tracemalloc" if use_tracemalloc else "rss",
        "peak_memory_bytes": int(peak_bytes),
        "peak_memory_mb": round(peak_bytes / (1024.0 * 1024.0), 2),
        "stats_wall_ms": round(elapsed * 1000.0, 2),
    }


# ---------------------------------------------------------------------------
# Measurement helpers
# ---------------------------------------------------------------------------


def _canonical_hash(result: Any) -> str:
    payload = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def _result_bytes(result: Any) -> Optional[int]:
    try:
        return len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return None


def _default_signature(result: Any) -> str:
    return _canonical_hash(result)


def _raw_list_signature(result: Any) -> str:
    if isinstance(result, list):
        first = result[0].get("event_id") if result and isinstance(result[0], dict) else None
        last = result[-1].get("event_id") if result and isinstance(result[-1], dict) else None
        return f"len={len(result)};first={first};last={last}"
    return _canonical_hash(result)


def _map_signature(result: Any) -> str:
    if isinstance(result, tuple) and len(result) == 2:
        return f"by_event={len(result[0])};by_settlement={len(result[1])}"
    return _canonical_hash(result)


def timed_runs(
    fn: Callable[[], Any],
    *,
    repeats: int,
    serialize_result: bool = True,
    signature: Callable[[Any], str] = _default_signature,
    keep_result: bool = False,
) -> Dict[str, Any]:
    durations: List[float] = []
    signatures: List[str] = []
    result = None
    for _ in range(repeats):
        t0 = time.perf_counter()
        result = fn()
        durations.append(time.perf_counter() - t0)
        signatures.append(signature(result))
    ms = [round(value * 1000.0, 3) for value in durations]
    ordered = sorted(ms)
    median = statistics.median(ordered)
    out = {
        "repeats": repeats,
        "median_ms": round(median, 3),
        "min_ms": round(ordered[0], 3),
        "max_ms": round(ordered[-1], 3),
        "first_ms": round(ms[0], 3),
        "timings_ms": ms,
        "repeat_stable": len(set(signatures)) == 1,
        "result_signature": signatures[-1],
        "result_bytes": _result_bytes(result) if serialize_result else None,
    }
    if keep_result:
        return out, result  # type: ignore[return-value]
    return out


# ---------------------------------------------------------------------------
# Query plan for one room
# ---------------------------------------------------------------------------


def build_query_plan(info: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return the measured query groups for a benchmark room."""

    m = info["measured"]
    payer = m["payer"]
    observer = m["observer"]
    cid = m["contract_id"]
    sid = m["settlement_event_id"]
    crid = m["credential_id"]
    window_from = m["window_from"]
    window_to = m["window_to"]
    live_cid = info["live_contract_measured"]
    role = info["bluegold_actor"]["role"]
    role_observer = info["bluegold_actor"]["observer"]
    baselines = [
        {
            "label": "no deals at all",
            "opening_cash": m["expected_opening_cash"],
            "flows": [],
            "starting_point": "start of history",
            "assumptions": ["none of the replicated deals happened"],
        },
        {
            "label": "half of the deals",
            "opening_cash": m["expected_opening_cash"],
            "flows": [
                {
                    "label": "half of the payer cash outflow",
                    "delta": -7000.0 * (m["n_payer_deals"] // 2),
                }
            ],
            "starting_point": "same opening cash; only half of the deals",
            "assumptions": ["only half of the payer's deals were executed"],
        },
    ]

    def _exec() -> Any:
        return explain_contract_execution(cid, observer=observer, rule_id="r1")

    def _contract() -> Any:
        return explain_contract(cid, observer=observer)

    def _contract_live() -> Any:
        return explain_contract(live_cid, observer=observer)

    def _settle() -> Any:
        return explain_settlement_event(sid, observer=observer)

    def _period_window() -> Any:
        return explain_account_period(
            payer, observer=observer, from_at=window_from, to_at=window_to
        )

    def _period_full() -> Any:
        return explain_account_period(payer, observer=observer)

    def _period_full_no_report() -> Any:
        return explain_account_period(
            payer, observer=observer, include_account_report=False
        )

    def _compare() -> Any:
        return compare_account_paths(payer, observer=observer, baselines=baselines)

    def _public() -> Any:
        return explain_public_history()

    def _role() -> Any:
        return explain_role_review(role, observer=role_observer)

    def _load_all() -> Any:
        return _load_all_events()

    def _all_right() -> Any:
        return _all_right_events()

    def _time_maps() -> Any:
        return _event_economic_time_maps()

    def _targeted_time_maps() -> Any:
        entries = _ledger_entries_for_account(payer)
        return _event_economic_time_maps_for_event_ids(
            [entry.get("event_id") for entry in entries]
        )

    def _contracts_for_account() -> Any:
        return _contracts_involving_account(payer)

    def _right_events_for_account_probe() -> Any:
        return _right_events_for_account(payer)

    def _settlement_event_lookup() -> Any:
        return _query_events_by_settlement_event_id(sid)

    def _ledger_for_event() -> Any:
        return _ledger_entries_for_event(sid)

    def _ledger_for_account() -> Any:
        return _ledger_entries_for_account(payer)

    def _right_events_for_cred() -> Any:
        return _right_events_for_credential(crid)

    return [
        # --- public read-only API -----------------------------------------
        {
            "key": "explain_contract_execution",
            "label": "explain_contract_execution (single execution, condition/transfer evidence)",
            "category": "public",
            "fn": _exec,
            "serialize": True,
            "signature": _default_signature,
            "assert": lambda r: (
                r.get("status") == "ok"
                and (r.get("condition") or {}).get("evidence_status") == "recorded"
                and isinstance(r.get("transfer_evidence"), dict)
                and float((r.get("actual") or {}).get("cash_total") or 0.0) == 7000.0
                and (r.get("terms") or {}).get("binding_status") == "verified"
                and not any(
                    item.get("code") in {"terms_digest_mismatch", "terms_rules_count_conflict"}
                    for item in (r.get("evidence_conflicts") or [])
                )
            ),
        },
        {
            "key": "explain_contract",
            "label": "explain_contract (settled deal: executions + control)",
            "category": "public",
            "fn": _contract,
            "serialize": True,
            "signature": _default_signature,
            "assert": lambda r: (
                r.get("status") == "ok"
                and len(r.get("executions") or []) == 1
                and (r.get("control") or {}).get("status") == "no_pending_rules"
                and ((r.get("executions") or [{}])[0].get("terms") or {}).get("status") == "proven"
            ),
        },
        {
            "key": "explain_contract_live",
            "label": "explain_contract (ACTIVE live contract: pending control)",
            "category": "public",
            "fn": _contract_live,
            "serialize": True,
            "signature": _default_signature,
            "assert": lambda r: (
                r.get("status") == "ok"
                and (r.get("control") or {}).get("status") == "pending_rules"
                and len(r.get("pending_rules") or []) == 1
            ),
        },
        {
            "key": "explain_settlement_event",
            "label": "explain_settlement_event",
            "category": "public",
            "fn": _settle,
            "serialize": True,
            "signature": _default_signature,
            "assert": lambda r: (
                r.get("status") == "ok"
                and float((r.get("actual") or {}).get("cash_total") or 0.0) == 7000.0
                and (r.get("terms") or {}).get("binding_status") == "verified"
                and not any(
                    item.get("code") in {"terms_digest_mismatch", "terms_rules_count_conflict"}
                    for item in (r.get("evidence_conflicts") or [])
                )
            ),
        },
        {
            "key": "explain_account_period_window",
            "label": "explain_account_period (from/to window)",
            "category": "public",
            "fn": _period_window,
            "serialize": True,
            "signature": _default_signature,
            "assert": lambda r: (
                r.get("status") == "ok"
                and len(r.get("entries") or []) == m["expected_window_entries"]
                and r.get("reconciliation", {}).get("cash_closing") is None
            ),
        },
        {
            "key": "explain_account_period_full",
            "label": "explain_account_period (full history)",
            "category": "public",
            "fn": _period_full,
            "serialize": True,
            "signature": _default_signature,
            "assert": lambda r: (
                r.get("status") == "ok"
                and len(r.get("entries") or []) == m["expected_entries_full"]
                and r.get("reconciliation", {}).get("cash_identity_holds") is True
                and float(r.get("reconciliation", {}).get("cash_closing") or 0.0) == m["expected_closing_cash"]
                and len(r.get("obligations", {}).get("pending_rules") or []) == m["expected_pending_rules"]
            ),
        },
        {
            "key": "explain_account_period_full_no_report",
            "label": "explain_account_period (full, include_account_report=False)",
            "category": "public",
            "fn": _period_full_no_report,
            "serialize": True,
            "signature": _default_signature,
            "assert": lambda r: r.get("status") == "ok" and len(r.get("entries") or []) == m["expected_entries_full"],
        },
        {
            "key": "compare_account_paths",
            "label": "compare_account_paths (full history + 2 baselines)",
            "category": "public",
            "fn": _compare,
            "serialize": True,
            "signature": _default_signature,
            "assert": lambda r: (
                r.get("status") == "ok"
                and (r.get("comparison") or {}).get("writes_ledger") is False
                and len((r.get("comparison") or {}).get("baselines") or []) == 2
                and float((r.get("comparison") or {}).get("actual", {}).get("cash_ending") or 0.0) == m["expected_closing_cash"]
            ),
        },
        {
            "key": "explain_public_history",
            "label": "explain_public_history",
            "category": "public",
            "fn": _public,
            "serialize": True,
            "signature": _default_signature,
            "assert": lambda r: r.get("status") == "ok" and r.get("audience") == "public" and r.get("entry_count") == 4,
        },
        {
            "key": "explain_role_review",
            "label": "explain_role_review (bank)",
            "category": "public",
            "fn": _role,
            "serialize": True,
            "signature": _default_signature,
            "assert": lambda r: r.get("status") == "ok" and r.get("role") == role,
        },
        # --- key internals -------------------------------------------------
        {
            "key": "_load_all_events",
            "label": "_load_all_events (legacy full event table load + JSON decode; no longer used by settlement/account-period)",
            "category": "internal",
            "fn": _load_all,
            "serialize": False,
            "signature": _raw_list_signature,
            "assert": lambda r: len(r) == info["event_count"],
        },
        {
            "key": "_all_right_events",
            "label": "_all_right_events (legacy full right_events table; no longer used by account-period)",
            "category": "internal",
            "fn": _all_right,
            "serialize": False,
            "signature": _raw_list_signature,
            "assert": lambda r: len(r) == info["right_event_count"],
        },
        {
            "key": "_event_economic_time_maps",
            "label": "_event_economic_time_maps (legacy all-events -> time maps; no longer used by account-period)",
            "category": "internal",
            "fn": _time_maps,
            "serialize": False,
            "signature": _map_signature,
            "assert": lambda r: len(r[0]) == info["event_count"],
        },
        {
            "key": "_event_economic_time_maps_for_event_ids",
            "label": "_event_economic_time_maps_for_event_ids (account ledger ids only; targeted lookup)",
            "category": "internal",
            "fn": _targeted_time_maps,
            "serialize": False,
            "signature": _map_signature,
            "assert": lambda r: len(r[0]) == 0
            and len(r[1]) == m["n_payer_deals"] + info["live_contract_count"],
        },
        {
            "key": "_query_events_by_settlement_event_id",
            "label": "_query_events_by_settlement_event_id (payload settlement id lookup)",
            "category": "internal",
            "fn": _settlement_event_lookup,
            "serialize": False,
            "signature": _raw_list_signature,
            "assert": lambda r: len(r) == 1
            and r[0].get("logical_type") == "contract.rule_executed"
            and str((r[0].get("payload") or {}).get("settlement_event_id") or "") == sid,
        },
        {
            "key": "_right_events_for_account",
            "label": "_right_events_for_account (account holder/actor lookup)",
            "category": "internal",
            "fn": _right_events_for_account_probe,
            "serialize": False,
            "signature": _raw_list_signature,
            "assert": lambda r: len(r) == 2 * m["n_payer_deals"],
        },
        {
            "key": "_contracts_involving_account",
            "label": "_contracts_involving_account (SQL raw-text candidate prefilter + exact token match)",
            "category": "internal",
            "fn": _contracts_for_account,
            "serialize": True,
            "signature": _raw_list_signature,
            "assert": lambda r: len(r) == m["n_payer_deals"] + info["live_contract_count"],
        },
        {
            "key": "_ledger_entries_for_event",
            "label": "_ledger_entries_for_event (WHERE event_id=?)",
            "category": "internal",
            "fn": _ledger_for_event,
            "serialize": True,
            "signature": _raw_list_signature,
            "assert": lambda r: len(r) == 4,
        },
        {
            "key": "_ledger_entries_for_account",
            "label": "_ledger_entries_for_account (WHERE account_id=?)",
            "category": "internal",
            "fn": _ledger_for_account,
            "serialize": True,
            "signature": _raw_list_signature,
            "assert": lambda r: len(r) == m["expected_entries_full"],
        },
        {
            "key": "_right_events_for_credential",
            "label": "_right_events_for_credential (indexed contrast)",
            "category": "internal",
            "fn": _right_events_for_cred,
            "serialize": True,
            "signature": _raw_list_signature,
            "assert": lambda r: len(r) == 2,
        },
    ]


def _default_repeats(events: int, override: Optional[int]) -> int:
    if override:
        return int(override)
    if events >= 100000:
        return 3
    if events >= 10000:
        return 5
    return 7


def measure_room(
    base_dir: str | Path,
    info: Dict[str, Any],
    *,
    repeats: Optional[int] = None,
    memory_mode: str = "rss",
) -> Dict[str, Any]:
    """Measure every query group in one room and prove the room is unchanged."""

    room = info["room"]
    before = read_only_state(base_dir, room)
    plan = build_query_plan(info)
    n = _default_repeats(info["event_count"], repeats)
    results: List[Dict[str, Any]] = []
    for spec in plan:
        fn = spec["fn"]
        # The first timed call is also the correctness probe; this avoids an
        # extra heavy call per group at 100k while keeping the assertion on a
        # real result.  No extra warm-up is performed because the connection
        # and imports were already exercised during room construction.
        timing, probe = timed_runs(
            fn,
            repeats=n,
            serialize_result=spec["serialize"],
            signature=spec["signature"],
            keep_result=True,
        )
        if not spec["assert"](probe):
            raise AssertionError(f"correctness assertion failed for {spec['key']}")
        del probe
        if not timing["repeat_stable"]:
            raise AssertionError(f"non-deterministic result for {spec['key']}: {timing['timings_ms']}")
        stats = run_stats(
            base_dir,
            room,
            fn,
            table_counts=info["table_counts"],
            memory_mode=memory_mode,
        )
        results.append(
            {
                "key": spec["key"],
                "label": spec["label"],
                "category": spec["category"],
                "repeats": n,
                **timing,
                "sql_selects": stats["sql_selects"],
                "rows_fetched": stats["rows_fetched"],
                "rows_examined_est": stats["rows_examined_est"],
                "full_scan_tables": stats["full_scan_tables"],
                "top_sql": stats["top_sql"],
                "memory_mode": stats["memory_mode"],
                "peak_memory_mb": stats["peak_memory_mb"],
                "peak_memory_bytes": stats["peak_memory_bytes"],
                "stats_wall_ms": stats["stats_wall_ms"],
                "unproxied_selects": stats["unproxied_selects"],
                "plan_errors": stats["plan_errors"],
            }
        )
    after = read_only_state(base_dir, room)
    _assert_read_only(before, after, f"measurements in room {room}")
    return {
        "query_results": results,
        "read_only": {
            "before_fingerprint": before,
            "after_fingerprint": after,
            "unchanged": True,
        },
    }


# ---------------------------------------------------------------------------
# Concurrent two-thread read check
# ---------------------------------------------------------------------------


def run_concurrent_reads(
    base_dir: str | Path,
    info: Dict[str, Any],
    *,
    serial_exec: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run two different read workloads concurrently and compare to serial hashes."""

    room = info["room"]
    m = info["measured"]
    payer = m["payer"]
    observer = m["observer"]
    cid = m["contract_id"]
    sid = m["settlement_event_id"]
    window_from = m["window_from"]
    window_to = m["window_to"]

    def _workload_a() -> List[Tuple[str, Any]]:
        return [
            (
                "explain_contract_execution",
                explain_contract_execution(cid, observer=observer, rule_id="r1"),
            ),
            ("explain_contract", explain_contract(cid, observer=observer)),
            ("explain_public_history", explain_public_history()),
        ]

    def _workload_b() -> List[Tuple[str, Any]]:
        return [
            (
                "explain_account_period_window",
                explain_account_period(payer, observer=observer, from_at=window_from, to_at=window_to),
            ),
            ("explain_contract", explain_contract(cid, observer=observer)),
        ]

    before = read_only_state(base_dir, room)
    # Serial baseline (also warms caches/imports).
    serial_start = time.perf_counter()
    serial_a = _workload_a()
    serial_b = _workload_b()
    serial_total_ms = round((time.perf_counter() - serial_start) * 1000.0, 2)
    serial_hashes = {
        "A": [(name, _canonical_hash(result)) for name, result in serial_a],
        "B": [(name, _canonical_hash(result)) for name, result in serial_b],
    }
    del serial_a, serial_b

    barrier = threading.Barrier(2)
    results: Dict[str, Any] = {}
    errors: Dict[str, str] = {}
    thread_ms: Dict[str, float] = {}

    def _worker(label: str, workload: Callable[[], List[Tuple[str, Any]]]) -> None:
        token = room_id_var.set(room)
        try:
            barrier.wait(timeout=30)
            t0 = time.perf_counter()
            out = workload()
            thread_ms[label] = round((time.perf_counter() - t0) * 1000.0, 2)
            results[label] = [(name, _canonical_hash(value)) for name, value in out]
        except BaseException as exc:  # pragma: no cover - reported
            errors[label] = f"{type(exc).__name__}: {exc}"
        finally:
            try:
                close_connection(room)
            except Exception:
                pass
            room_id_var.reset(token)

    threads = [
        threading.Thread(target=_worker, args=("A", _workload_a), name="bench-read-A"),
        threading.Thread(target=_worker, args=("B", _workload_b), name="bench-read-B"),
    ]
    wall_start = time.perf_counter()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    concurrent_total_ms = round((time.perf_counter() - wall_start) * 1000.0, 2)
    alive = [thread.name for thread in threads if thread.is_alive()]
    after = read_only_state(base_dir, room)
    _assert_read_only(before, after, "concurrent reads")
    matches = {
        "A": results.get("A") == serial_hashes["A"],
        "B": results.get("B") == serial_hashes["B"],
    }
    return {
        "serial_total_ms": serial_total_ms,
        "concurrent_total_ms": concurrent_total_ms,
        "thread_ms": thread_ms,
        "matches_serial": matches,
        "stable": (not errors) and (not alive) and all(matches.values()),
        "errors": errors,
        "alive_threads": alive,
        "read_only_unchanged": before == after,
        "workload": {
            "A": ["explain_contract_execution", "explain_contract", "explain_public_history"],
            "B": ["explain_account_period_window", "explain_contract"],
        },
        "serial_hashes": serial_hashes,
        "thread_hashes": results,
    }


# ---------------------------------------------------------------------------
# Hub-account quadratic probe
# ---------------------------------------------------------------------------


def run_quadratic_probe(
    base_dir: str | Path,
    *,
    deal_counts: Sequence[int] = (100, 200, 400, 800),
    repeats: int = 3,
    profile_last: bool = False,
    out_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Measure explain_account_period for a single hub account at growing F."""

    rows: List[Dict[str, Any]] = []
    base = Path(base_dir)
    for deal_count in deal_counts:
        room = f"hub-{deal_count}"
        with isolated_env(base_dir, room, REFERENCE_NOW):
            info = build_hub_room(base_dir, room, deal_count)
            assert info["invariants"]["event_budget_exact"]
            fn_period = lambda: explain_account_period("user:hub", observer="user:hub")
            fn_load = lambda: _load_all_events()
            fn_ledger = lambda: _ledger_entries_for_account("user:hub")
            fn_contracts = lambda: _contracts_involving_account("user:hub")

            probe = fn_period()
            assert probe.get("status") == "ok", probe.get("status")
            assert len(probe.get("entries") or []) == 2 * deal_count
            assert len(probe.get("flows") or []) == deal_count
            assert probe["reconciliation"]["cash_identity_holds"] is True
            assert float(probe["reconciliation"]["cash_closing"]) == 3000.0
            assert float(probe["reconciliation"]["cash_opening_implied"]) == info["expected_opening_cash"]
            assert probe["obligations"]["pending_rules"] == []
            del probe

            period = timed_runs(
                fn_period,
                repeats=repeats,
                serialize_result=False,
                signature=lambda r: f"entries={len(r.get('entries') or [])};flows={len(r.get('flows') or [])};closing={r['reconciliation']['cash_closing']}",
            )
            load = timed_runs(fn_load, repeats=repeats, serialize_result=False, signature=_raw_list_signature)
            ledger = timed_runs(fn_ledger, repeats=repeats, serialize_result=False, signature=_raw_list_signature)
            contracts = timed_runs(fn_contracts, repeats=repeats, serialize_result=False, signature=_raw_list_signature)
            row = {
                "deals": deal_count,
                "events": info["event_count"],
                "flows": deal_count,
                "entries": 2 * deal_count,
                "contracts": info["contract_count"],
                "ledger_rows": info["ledger_count"],
                "account_period_median_ms": period["median_ms"],
                "account_period_min_ms": period["min_ms"],
                "account_period_max_ms": period["max_ms"],
                "load_all_events_median_ms": load["median_ms"],
                "ledger_for_account_median_ms": ledger["median_ms"],
                "contracts_involving_account_median_ms": contracts["median_ms"],
                "ms_per_flow": round(period["median_ms"] / deal_count, 4),
                "build_seconds": round(info["build_seconds"], 3),
            }
            rows.append(row)
            if profile_last and deal_count == max(deal_counts) and out_dir is not None:
                profile_dir = Path(out_dir) / "profiles"
                profile_dir.mkdir(parents=True, exist_ok=True)
                prof = cProfile.Profile()
                prof.enable()
                fn_period()
                prof.disable()
                prof_path = profile_dir / f"hub-{deal_count}.prof"
                prof.dump_stats(str(prof_path))
                row["profile_file"] = str(prof_path)
                row["profile_top"] = _top_profile_entries(prof, limit=12)

    def _slope(a: Dict[str, Any], b: Dict[str, Any]) -> Optional[float]:
        if not a["account_period_median_ms"] or not b["account_period_median_ms"]:
            return None
        try:
            return round(
                math.log(b["account_period_median_ms"] / a["account_period_median_ms"])
                / math.log(b["deals"] / a["deals"]),
                3,
            )
        except (ValueError, ZeroDivisionError):
            return None

    for i in range(1, len(rows)):
        rows[i]["log_log_slope_vs_prev"] = _slope(rows[i - 1], rows[i])
    return {
        "method": "one hub account owns every deal; flows=deals, entries=2*deals; no bluegold/live contracts",
        "rows": rows,
        "note": "slope near 2 indicates the O(flows x entries) sort in accounts.py; near 1 indicates linear loading dominates",
    }


def _top_profile_entries(prof: cProfile.Profile, limit: int = 12) -> List[Dict[str, Any]]:
    stats = pstats.Stats(prof)
    entries: List[Dict[str, Any]] = []
    for (filename, lineno, funcname), (cc, nc, tt, ct, _callers) in stats.stats.items():
        short = Path(filename).name
        entries.append(
            {
                "location": f"{short}:{lineno}({funcname})",
                "calls": int(nc),
                "tottime_ms": round(tt * 1000.0, 2),
                "cumtime_ms": round(ct * 1000.0, 2),
            }
        )
    entries.sort(key=lambda item: item["cumtime_ms"], reverse=True)
    return entries[:limit]


# ---------------------------------------------------------------------------
# cProfile for the main room
# ---------------------------------------------------------------------------


def profile_room(
    base_dir: str | Path,
    info: Dict[str, Any],
    out_dir: str | Path,
) -> Dict[str, Any]:
    profile_dir = Path(out_dir) / "profiles"
    profile_dir.mkdir(parents=True, exist_ok=True)
    m = info["measured"]
    targets: List[Tuple[str, Callable[[], Any]]] = [
        (
            "explain_settlement_event",
            lambda: explain_settlement_event(m["settlement_event_id"], observer=m["observer"]),
        ),
        (
            "explain_account_period_full",
            lambda: explain_account_period(m["payer"], observer=m["observer"]),
        ),
        ("_load_all_events", lambda: _load_all_events()),
    ]
    out: Dict[str, Any] = {}
    for key, fn in targets:
        prof = cProfile.Profile()
        prof.enable()
        fn()
        prof.disable()
        path = profile_dir / f"{info['event_count']}-{key}.prof"
        prof.dump_stats(str(path))
        out[key] = {"profile_file": str(path), "top": _top_profile_entries(prof, limit=12)}
    return out


# ---------------------------------------------------------------------------
# Report rendering
# ---------------------------------------------------------------------------


def _fmt_ms(value: Any) -> str:
    if value is None:
        return "-"
    if value >= 1000:
        return f"{value / 1000.0:.2f}s"
    return f"{value:.1f}"


def _fmt_bytes(value: Any) -> str:
    if value is None:
        return "n/a"
    if value >= 1024 * 1024:
        return f"{value / (1024.0 * 1024.0):.2f}MB"
    if value >= 1024:
        return f"{value / 1024.0:.1f}kB"
    return f"{value}B"


def _fmt_kb(value: Any) -> str:
    if value is None:
        return "n/a"
    if value >= 1024 * 1024:
        return f"{value / (1024.0 * 1024.0):.2f}MB"
    return f"{value / 1024.0:.1f}kB"


def _scan_text(full_scan_tables: Dict[str, Dict[str, Any]]) -> str:
    if not full_scan_tables:
        return "-"
    parts = []
    for table, bucket in sorted(full_scan_tables.items()):
        parts.append(f"{table}×{bucket['scans']}")
    return ", ".join(parts)


def render_report(payload: Dict[str, Any]) -> str:
    lines: List[str] = []
    meta = payload["metadata"]
    lines.append("# 经济解释只读查询性能基准（P3/P7）")
    lines.append("")
    lines.append(f"- 生成时间（UTC）: {meta['generated_at_utc']}")
    lines.append(f"- Git HEAD: `{meta['git_head']}`（工作区可能存在其他代理未提交修改）")
    lines.append(f"- Python: {meta['python']} / SQLite: {meta['sqlite']}")
    lines.append(f"- 平台: {meta['platform']}")
    lines.append(f"- 说明: {meta['notes']}")
    lines.append("")
    lines.append("## 数据构造与不变量")
    lines.append("")
    lines.append(meta["construction"])
    lines.append("")
    lines.append("| 规模 target | events | ledger | rights | right_events | contracts | accounts | DB | build |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for scale in payload["scales"]:
        info = scale["info"]
        db = info["db_sizes"]["total_bytes"]
        lines.append(
            f"| {info['target_events']} | {info['event_count']} | {info['ledger_count']} | "
            f"{info['rights_count']} | {info['right_event_count']} | {info['contract_count']} | "
            f"{info['account_count']} | {_fmt_bytes(db)} | {info['build_seconds']:.2f}s |"
        )
    lines.append("")
    index_names = payload["scales"][0]["info"].get("explanation_indexes") if payload["scales"] else None
    if index_names is not None:
        lines.append(
            "解释只读辅助索引（init_schema 幂等创建，旧库下次初始化补齐）: "
            + (", ".join(f"`{name}`" for name in index_names) if index_names else "无")
        )
        lines.append("")
    lines.append("事件构成：")
    lines.append("")
    for scale in payload["scales"]:
        comp = scale["info"]["composition"]
        comp_text = ", ".join(f"{k}×{v}" for k, v in sorted(comp.items()))
        lines.append(f"- {scale['info']['event_count']}：{comp_text}")
    lines.append("")
    lines.append("不变量：所有 payer/payee 账户的 `closing cash = implied opening + SUM(CASH ledger deltas)` 在构建后断言；")
    lines.append("replicated ledger 行全部关联到 `contract.rule_executed` 的 `settlement_event_id`；")
    lines.append("`condition_evidence.reads` 的 `cash:<payer>` 值等于该笔执行前付款人的实际运行余额；")
    lines.append("所有测量前后指纹一致（只读）。")
    lines.append("")

    for scale in payload["scales"]:
        info = scale["info"]
        m = info["measured"]
        lines.append(f"## 规模 {info['event_count']} 条事件")
        lines.append("")
        lines.append(
            f"数据：events={info['event_count']}，ledger={info['ledger_count']}，"
            f"rights={info['rights_count']}，right_events={info['right_event_count']}，"
            f"contracts={info['contract_count']}（SETTLED {info['settled_contracts']} / ACTIVE {info['active_contracts']}），"
            f"accounts={info['account_count']}；DB={_fmt_bytes(info['db_sizes']['total_bytes'])}"
            f"（main {_fmt_bytes(info['db_sizes']['db_bytes'])} + WAL {_fmt_bytes(info['db_sizes']['wal_bytes'])}）；"
            f"构造 {info['build_seconds']:.2f}s。"
        )
        lines.append("")
        lines.append(
            f"被测对象：payer/observer=`{m['payer']}`，deal 合约=`{m['contract_id']}`，"
            f"settlement=`{m['settlement_event_id']}`，live 合约=`{info['live_contract_measured']}`；"
            f"重复次数 n={scale['repeats']}。"
        )
        lines.append("")
        lines.append("### 公共只读查询")
        lines.append("")
        lines.append("| 查询 | median | min / max | first | SQL SELECT | rows fetched | rows examined* | result | peak mem | full scans | stable |")
        lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
        for row in scale["query_results"]:
            if row["category"] != "public":
                continue
            lines.append(
                f"| {row['label']} | {_fmt_ms(row['median_ms'])} | {_fmt_ms(row['min_ms'])} / {_fmt_ms(row['max_ms'])} | "
                f"{_fmt_ms(row['first_ms'])} | {row['sql_selects']} | {row['rows_fetched']} | {row['rows_examined_est']} | "
                f"{_fmt_kb(row['result_bytes'])} | {row['peak_memory_mb']:.1f}MB | {_scan_text(row['full_scan_tables'])} | "
                f"{'yes' if row['repeat_stable'] else 'NO'} |"
            )
        lines.append("")
        lines.append("### 关键内部原语")
        lines.append("")
        lines.append("| 内部函数 | median | min / max | first | SQL SELECT | rows fetched | rows examined* | result | peak mem | full scans | stable |")
        lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
        for row in scale["query_results"]:
            if row["category"] != "internal":
                continue
            lines.append(
                f"| {row['label']} | {_fmt_ms(row['median_ms'])} | {_fmt_ms(row['min_ms'])} / {_fmt_ms(row['max_ms'])} | "
                f"{_fmt_ms(row['first_ms'])} | {row['sql_selects']} | {row['rows_fetched']} | {row['rows_examined_est']} | "
                f"{_fmt_kb(row['result_bytes'])} | {row['peak_memory_mb']:.1f}MB | {_scan_text(row['full_scan_tables'])} | "
                f"{'yes' if row['repeat_stable'] else 'NO'} |"
            )
        lines.append("")
        lines.append("### 重复/并发/只读")
        lines.append("")
        conc = scale["concurrency"]
        ro = scale["read_only"]
        lines.append(
            f"- 只读指纹：测量前后一致 = {ro['unchanged']}；"
            f"`total_changes` {ro['before_fingerprint'].get('total_changes')} → {ro['after_fingerprint'].get('total_changes')}。"
        )
        if conc.get("skipped"):
            lines.append("- 并发两线程：本 run 以 `--no-concurrency` 跳过。")
        else:
            lines.append(
                f"- 并发两线程：A={conc['workload']['A']}，B={conc['workload']['B']}；"
                f"串行合计 {_fmt_ms(conc['serial_total_ms'])}，并发墙钟 {_fmt_ms(conc['concurrent_total_ms'])}，"
                f"线程耗时 {conc['thread_ms']}；结果与串行一致={conc['matches_serial']}；"
                f"errors={conc['errors']}，alive={conc['alive_threads']}，stable={conc['stable']}。"
            )
        lines.append("- 缓存：解释服务没有结果缓存（同一观察者/截止点重复调用会重新执行全部查询）；上表 first 与 median 的差异与重复稳定性已列出。")
        lines.append("")
        lines.append("### 每查询 full-scan / 行扫描明细（仅列有全表扫描或行数最高的 SQL）")
        lines.append("")
        lines.append("| 查询 | 全表扫描 | SQL 片段 |")
        lines.append("|---|---|---|")
        for row in scale["query_results"]:
            for item in row["top_sql"][:4]:
                scans = ", ".join(f"{t}×{c}" for t, c in (item.get("full_scan_tables") or {}).items())
                if not scans and item["rows_examined_est"] < 1000:
                    continue
                snippet = item["sql"][:150].replace("|", "\\|")
                lines.append(
                    f"| {row['key']} | {scans or '-'} | `{snippet}`（calls={item['calls']}, fetched={item['rows_fetched']}, examined≈{item['rows_examined_est']}） |"
                )
        lines.append("")

    quad = payload.get("quadratic")
    if quad:
        lines.append("## Hub-account 二次方探针")
        lines.append("")
        lines.append(quad["method"])
        lines.append("")
        lines.append("| deals | events | flows | entries | account_period median | load_all median | ms/flow | 对数斜率 vs 上一点 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for row in quad["rows"]:
            lines.append(
                f"| {row['deals']} | {row['events']} | {row['flows']} | {row['entries']} | "
                f"{_fmt_ms(row['account_period_median_ms'])} | {_fmt_ms(row['load_all_events_median_ms'])} | "
                f"{row['ms_per_flow']} | {row.get('log_log_slope_vs_prev', '-')} |"
            )
        lines.append("")
        lines.append(quad["note"])
        lines.append("")

    profiles = payload.get("profiles")
    if profiles:
        lines.append("## cProfile 热点（累计时间 Top）")
        lines.append("")
        for scale_key, targets in profiles.items():
            lines.append(f"### {scale_key}")
            lines.append("")
            for name, data in targets.items():
                lines.append(f"**{name}**（`{data['profile_file']}`）")
                lines.append("")
                lines.append("| 位置 | calls | tottime | cumtime |")
                lines.append("|---|---|---|---|")
                for item in data["top"][:8]:
                    lines.append(
                        f"| `{item['location']}` | {item['calls']} | {item['tottime_ms']:.1f}ms | {item['cumtime_ms']:.1f}ms |"
                    )
                lines.append("")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _git_head() -> str:
    import subprocess

    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10,
        )
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def _parse_scales(text: str) -> List[int]:
    scales = sorted({int(part.strip()) for part in str(text).split(",") if part.strip()})
    if not scales:
        raise argparse.ArgumentTypeError("at least one scale is required")
    return scales


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Benchmark read-only economic explanations on isolated SQLite rooms.",
    )
    parser.add_argument(
        "--scales",
        default="1000,10000,100000",
        help="comma-separated event budgets (default: 1000,10000,100000)",
    )
    parser.add_argument(
        "--repeats",
        type=int,
        default=None,
        help="override repeat count for every query (default: 7/5/3 by scale)",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="output directory (default: fresh temp directory; never backend/data)",
    )
    parser.add_argument("--skip-quadratic", action="store_true", help="skip the hub-account probe")
    parser.add_argument(
        "--hub-deals",
        default="100,200,400,800",
        help="hub deal counts for the quadratic probe (default: 100,200,400,800)",
    )
    parser.add_argument(
        "--profile",
        action="store_true",
        help="run cProfile on the smallest scale >= 10000 (or the largest) and the largest hub room",
    )
    parser.add_argument(
        "--tracemalloc",
        action="store_true",
        help="measure peak Python allocations with tracemalloc (precise, ~3-4x slower) instead of RSS",
    )
    parser.add_argument("--no-concurrency", action="store_true", help="skip two-thread read check")
    parser.add_argument("--json-only", action="store_true", help="do not print report tables")
    args = parser.parse_args(argv)

    scales = _parse_scales(args.scales)
    if args.out:
        out_dir = Path(args.out).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
    else:
        out_dir = Path(tempfile.mkdtemp(prefix="ifrontier-econ-bench-"))
    base_dir = out_dir / "rooms"
    base_dir.mkdir(parents=True, exist_ok=True)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    payload: Dict[str, Any] = {
        "metadata": {
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "git_head": _git_head(),
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "platform": platform.platform(),
            "out_dir": str(out_dir),
            "base_dir": str(base_dir),
            "scales": scales,
            "repeats_override": args.repeats,
            "notes": (
                "Isolated temp rooms; no model/network/player DB. rows examined* is an "
                "EXPLAIN QUERY PLAN estimate: full SCAN tables are charged their current "
                "row count, index SEARCH is charged fetched rows. peak mem is the process "
                "working set sampled every ~10ms (or tracemalloc when --tracemalloc is used). "
                "Reads run against the room's real schema as initialised by init_schema(), "
                "including the additive explanation indexes (events settlement id, "
                "right_events holder/actor, contracts party JSON); a room whose indexes are "
                "missing still returns identical results through plain-SQL scan fallbacks."
            ),
            "construction": (
                "small real-service template (ContractService create/sign×2/activate/run_rules with "
                "CASH 7000 + RIGHT 1, real rights.issue_credential, real EventEnvelope[NewsBroadcastedPayload] "
                "via SqliteEventStore) -> per room: real blue-gold scenario (74 events, 4 SETTLED contracts, "
                "2 ACTIVE real interval contracts; fixture accounts funded only via create_account) -> "
                "template rows replicated with fresh deterministic ids, remapped accounts/rights/settlement ids "
                "and running balances; 1 news.broadcasted per deal; exactly target events; closing cash identity "
                "asserted for every payer/payee account; 2 live interval contracts stay ACTIVE with 2 pending "
                "rules so explain_contract control and explain_account_period fan-out are exercised. "
                "Replicated deals are NOT replayed through balance-updating helpers: create_account is called "
                "with the intended closing cash, then the real blue-gold/live contracts move cash through real "
                "execution; copied ledger rows explain the implied opening (0 for payees, 10000+7000*(n-1) for "
                "payers); no direct UPDATE accounts; cash identity is asserted. Replicated background "
                "news.broadcasted rows use the real EventEnvelope/NewsBroadcastedPayload schema through the event "
                "store (full delivery pipeline only for the real blue-gold scenario); explanations never read "
                "news tables. Copied receipt payloads (rule_executed / settled / defaulted if present) carry a "
                "terms_digest / terms_rules_count recomputed from the remapped contract terms with the real "
                "writer's canonicalisation; legacy payloads without those fields are not given a fabricated digest."
            ),
        },
        "scales": [],
        "quadratic": None,
        "profiles": None,
    }

    print(f"[bench] out_dir={out_dir}")
    print(f"[bench] base_dir={base_dir} (isolated; real backend/data untouched)")

    try:
        for target in scales:
            room = f"bench-{target}-{run_id}"
            print(f"[bench] building room {room} target_events={target} ...", flush=True)
            with isolated_env(base_dir, room, REFERENCE_NOW):
                info = build_benchmark_room(base_dir, room, target)
                print(
                    f"[bench] built: events={info['event_count']} ledger={info['ledger_count']} "
                    f"rights={info['rights_count']} right_events={info['right_event_count']} "
                    f"contracts={info['contract_count']} accounts={info['account_count']} "
                    f"db={_fmt_bytes(info['db_sizes']['total_bytes'])} build={info['build_seconds']:.2f}s",
                    flush=True,
                )
                measured = measure_room(
                    base_dir,
                    info,
                    repeats=args.repeats,
                    memory_mode="tracemalloc" if args.tracemalloc else "rss",
                )
                concurrency = None
                if not args.no_concurrency:
                    concurrency = run_concurrent_reads(base_dir, info)
                    print(
                        f"[bench] concurrency: serial={concurrency['serial_total_ms']:.1f}ms "
                        f"concurrent={concurrency['concurrent_total_ms']:.1f}ms stable={concurrency['stable']}",
                        flush=True,
                    )
                else:
                    concurrency = {
                        "skipped": True,
                        "stable": None,
                        "matches_serial": {},
                        "errors": {},
                        "alive_threads": [],
                        "workload": {},
                        "serial_total_ms": None,
                        "concurrent_total_ms": None,
                        "thread_ms": {},
                        "read_only_unchanged": True,
                    }
                payload["scales"].append(
                    {
                        "info": info,
                        "repeats": measured["query_results"][0]["repeats"],
                        "query_results": measured["query_results"],
                        "read_only": measured["read_only"],
                        "concurrency": concurrency,
                    }
                )

            print(f"[bench] scale {target} done.", flush=True)

        if not args.skip_quadratic:
            hub_counts = [int(x) for x in args.hub_deals.split(",") if x.strip()]
            print(f"[bench] quadratic hub probe deals={hub_counts} ...", flush=True)
            payload["quadratic"] = run_quadratic_probe(
                base_dir,
                deal_counts=hub_counts,
                repeats=args.repeats or 3,
                profile_last=args.profile,
                out_dir=out_dir,
            )
            print("[bench] quadratic probe done.", flush=True)

        if args.profile:
            # Profiling the 100k room would add several minutes for little
            # extra signal; the 10k room already exposes the same functions
            # and full-scan paths.  The quadratic hub profile covers the flow
            # sort path.  Pass --scales 100000 alone to profile that room.
            candidates = [s for s in payload["scales"] if s["info"]["event_count"] >= 10000]
            profile_scale = (
                min(candidates, key=lambda s: s["info"]["event_count"])
                if candidates
                else max(payload["scales"], key=lambda s: s["info"]["event_count"])
            )
            print(
                f"[bench] profiling scale {profile_scale['info']['event_count']} ...",
                flush=True,
            )
            with isolated_env(base_dir, profile_scale["info"]["room"], REFERENCE_NOW):
                payload["profiles"] = {
                    f"scale-{profile_scale['info']['event_count']}": profile_room(
                        base_dir, profile_scale["info"], out_dir
                    )
                }

        report = render_report(payload)
        (out_dir / "report.md").write_text(report, encoding="utf-8")
        (out_dir / "bench-results.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if not args.json_only:
            print(report)
        print(f"[bench] report: {out_dir / 'report.md'}")
        print(f"[bench] json:   {out_dir / 'bench-results.json'}")
        return 0
    except BaseException as exc:
        payload["error"] = f"{type(exc).__name__}: {exc}"
        try:
            (out_dir / "bench-error.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception:
            pass
        import traceback

        traceback.print_exc()
        print(f"[bench] FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
