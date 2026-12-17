"""Explicit room-level attestation world initialisation and read-only readiness.

The default certification world (``registry:default`` issuing officer plus the
independent ``registry:review`` seat) is world state, not a read-model cache.
Read-only services (credit history, news evidence, contract references, ...)
must never register it, create schema, accounts, ledger entries or events as a
side effect of a query.  Room bootstrapping and explicit old-room migrations
call :func:`ensure_room_attestation_world` instead.

Initialisation contract
-----------------------
* Only an explicit call writes the default world.  It uses the real
  :class:`~ifrontier.services.attestation_services.AttestationService` with
  ``ensure_defaults=False`` and calls ``ensure_default_agency(now=...)``.
* ``now`` is the room's economic clock when omitted (``economic_now()``); an
  explicit ``now`` is validated and used verbatim.  No wall-clock timestamp and
  no back-dating to an earlier day is invented.
* The four default service accounts start at zero cash.  Nothing is minted,
  transferred or back-filled; a bond must be funded through the existing real
  funding paths when a guarantee actually needs cash.
* Repeated calls (same room, reconnect, restart, new thread connection) are
  idempotent: existing default services/accounts are reused and no duplicate
  service registrations, accounts or events are written.
* No adapter is invoked (``attestation_adapter_calls`` stays empty).

Read-only readiness
-------------------
The helpers in this module only issue ``SELECT`` statements (or delegate to
the infrastructure read-only ``schema_guard`` once available).  They never run
DDL, never commit and never touch business rows.  Callers use them to return a
structured ``not_initialized`` / ``schema_ready`` status instead of creating
tables or default services while serving a read.

Room migration entry points
---------------------------
* New rooms: ``init_schema()`` prepares base/attestation/news-evidence schema,
  then :func:`ensure_room_attestation_world` registers the default world.
* Old rooms without attestation/news-evidence tables: reads return structured
  not-initialised results (never DDL).  An explicit migration calls
  ``init_attestation_schema()`` / ``init_news_evidence_schema()`` (or
  ``init_schema()``) and :func:`ensure_room_attestation_world`.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from ifrontier.infra.sqlite import attestations as attestation_store
from ifrontier.infra.sqlite import news_evidence as news_evidence_store
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services.game_time import economic_now, parse_time_utc

DEFAULT_ISSUER_SERVICE_ID = "registry:default"
DEFAULT_REVIEWER_SERVICE_ID = "registry:review"
DEFAULT_WORLD_SERVICES = (DEFAULT_ISSUER_SERVICE_ID, DEFAULT_REVIEWER_SERVICE_ID)
DEFAULT_WORLD_ACCOUNTS = (
    "registry:default:bond",
    "registry:default:operating",
    "registry:review:operating",
    "registry:review:bond",
)

# Deterministic ordered table lists (mirroring the storage modules) so status
# payloads and tests are stable across Python runs.
ATTESTATION_TABLES = (
    attestation_store.TABLE_SERVICES,
    attestation_store.TABLE_QUOTES,
    attestation_store.TABLE_CASES,
    attestation_store.TABLE_MATERIALS,
    attestation_store.TABLE_CLAIMS,
    attestation_store.TABLE_CHALLENGES,
    attestation_store.TABLE_REVIEWS,
    attestation_store.TABLE_DECISIONS,
    attestation_store.TABLE_ADAPTER_CALLS,
    attestation_store.TABLE_BOND_RESERVATIONS,
    attestation_store.TABLE_PAYMENTS,
)
NEWS_EVIDENCE_TABLES = (
    news_evidence_store.TABLE_PACKS,
    news_evidence_store.TABLE_ITEMS,
    news_evidence_store.TABLE_DECLARATIONS,
    news_evidence_store.TABLE_DISCLOSURES,
    news_evidence_store.TABLE_BINDINGS,
    news_evidence_store.TABLE_SUBMISSIONS,
)

# Human-readable caveat used by read-only results before migration.
NOT_INITIALIZED_CAVEAT = (
    "The room's attestation (or news-evidence) schema is not initialized yet. "
    "Reads do not create tables or default agencies; absence of visible records "
    "does not establish that no obligations, cases or guarantees exist. Run the "
    "explicit room migration/initialization before relying on this data."
)
BEFORE_WORLD_INIT_CAVEAT = (
    "The default attestation world was initialized after this as_of cutoff; it is "
    "not shown as existing, registered or having emitted events at or before this "
    "cutoff. Earlier views are replayed from created/occurred timestamps only."
)


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def resolve_economic_now(now: object | None = None) -> tuple[datetime, str]:
    """Resolve the world-initialisation instant from the room clock or ``now``."""
    if now is None:
        return economic_now(), "economic_clock"
    try:
        parsed = parse_time_utc(now, name="now")
    except ValueError as exc:
        raise ValueError("now must be a valid ISO-8601 timestamp") from exc
    return parsed, "explicit"


# ---------------------------------------------------------------------------
# Read-only schema readiness (SELECT only; never DDL/commit)
# ---------------------------------------------------------------------------


def schema_guard_module() -> Any | None:
    """Return the infrastructure read-only schema guard when it is present."""
    try:
        from ifrontier.infra.sqlite import schema_guard  # type: ignore[attr-defined]

        return schema_guard
    except Exception:  # pragma: no cover - guard landed by the schema owner
        return None


def table_exists(name: object) -> bool:
    """Whether ``name`` exists in the current room DB (SELECT only)."""
    table = str(name or "").strip()
    if not table:
        return False
    guard = schema_guard_module()
    if guard is not None and hasattr(guard, "table_exists"):
        try:
            return bool(guard.table_exists(get_connection(), table))
        except Exception:
            pass
    try:
        row = get_connection().execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def missing_tables(names: object) -> list[str]:
    """Return the subset of ``names`` whose table is absent (SELECT only)."""
    ordered = [str(name) for name in names]  # type: ignore[union-attr]
    guard = schema_guard_module()
    if guard is not None and hasattr(guard, "tables_exist"):
        try:
            present = bool(guard.tables_exist(get_connection(), ordered))
            if present:
                return []
        except Exception:
            pass
    return [name for name in ordered if not table_exists(name)]


def schema_not_initialized_types() -> tuple[type[BaseException], ...]:
    """Exception type(s) raised by the storage layer for a missing schema."""
    guard = schema_guard_module()
    error_type = getattr(guard, "SchemaNotInitializedError", None) if guard is not None else None
    if isinstance(error_type, type) and issubclass(error_type, BaseException):
        return (error_type,)
    return ()


def is_schema_not_initialized_error(exc: BaseException) -> bool:
    """True when ``exc`` denotes an uninitialised/partially migrated room."""
    if type(exc).__name__ == "SchemaNotInitializedError":
        return True
    types = schema_not_initialized_types()
    if types and isinstance(exc, types):
        return True
    if isinstance(exc, sqlite3.OperationalError):
        message = str(exc).lower()
        if "no such table" in message or "no such column" in message:
            return True
    return False


def attestation_schema_status() -> dict[str, Any]:
    """Read-only readiness of the attestation tables (no DDL)."""
    missing = missing_tables(ATTESTATION_TABLES)
    return {
        "schema": "not_initialized" if missing else "ready",
        "schema_ready": not missing,
        "required_tables": list(ATTESTATION_TABLES),
        "missing_tables": missing,
    }


def news_evidence_schema_status() -> dict[str, Any]:
    """Read-only readiness of the news-evidence tables (no DDL)."""
    missing = missing_tables(NEWS_EVIDENCE_TABLES)
    return {
        "schema": "not_initialized" if missing else "ready",
        "schema_ready": not missing,
        "required_tables": list(NEWS_EVIDENCE_TABLES),
        "missing_tables": missing,
    }


def _parse_created(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        return parse_time_utc(value, name="created_at")
    except ValueError:
        return None


def _read_default_services() -> dict[str, dict[str, Any]]:
    """Read the two default service rows (SELECT only; empty when unavailable)."""
    if missing_tables((attestation_store.TABLE_SERVICES,)):
        return {}
    try:
        rows = get_connection().execute(
            "SELECT service_id, kind, status, controller_id, created_at, updated_at "
            "FROM attestation_services WHERE lower(service_id) IN (?, ?)",
            (DEFAULT_ISSUER_SERVICE_ID, DEFAULT_REVIEWER_SERVICE_ID),
        ).fetchall()
    except sqlite3.Error:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        sid = str(row["service_id"] or "").strip().lower()
        if sid:
            out[sid] = {
                "service_id": str(row["service_id"]),
                "kind": row["kind"],
                "status": row["status"],
                "controller_id": row["controller_id"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
    return out


def _read_accounts(account_ids: object) -> list[str]:
    """Read the current world accounts' ids only (SELECT only)."""
    ids = [str(item) for item in account_ids]  # type: ignore[union-attr]
    if not ids or not table_exists("accounts"):
        return []
    marks = ",".join("?" for _ in ids)
    try:
        rows = get_connection().execute(
            f"SELECT account_id FROM accounts WHERE lower(account_id) IN ({marks})",
            tuple(ids),
        ).fetchall()
    except sqlite3.Error:
        return []
    return sorted(str(row["account_id"] or "").strip().lower() for row in rows)


def world_status() -> dict[str, Any]:
    """Current DB readiness of the schema and default certification world.

    ``status``:
      * ``not_initialized`` - required tables are missing (read-only refusal);
      * ``schema_ready``    - tables exist but default agency rows are absent;
      * ``initialized``     - tables exist and both default services are present.
    """
    schema = attestation_schema_status()
    schema_ready = bool(schema["schema_ready"])
    services = _read_default_services() if schema_ready else {}
    issuer = services.get(DEFAULT_ISSUER_SERVICE_ID)
    reviewer = services.get(DEFAULT_REVIEWER_SERVICE_ID)
    initialized = bool(schema_ready and issuer is not None and reviewer is not None)
    if not schema_ready:
        status = "not_initialized"
    elif initialized:
        status = "initialized"
    else:
        status = "schema_ready"
    return {
        "status": status,
        "schema_ready": schema_ready,
        "world_initialized": initialized,
        "required_tables": list(ATTESTATION_TABLES),
        "missing_tables": list(schema["missing_tables"]),
        "default_agency": {
            "issuer": "registered" if issuer else ("absent" if schema_ready else "unverified"),
            "reviewer": "registered" if reviewer else ("absent" if schema_ready else "unverified"),
            "issuer_service_id": DEFAULT_ISSUER_SERVICE_ID,
            "reviewer_service_id": DEFAULT_REVIEWER_SERVICE_ID,
            "issuer_registered_at": issuer.get("created_at") if issuer else None,
            "reviewer_registered_at": reviewer.get("created_at") if reviewer else None,
        },
    }


def world_status_at_as_of(as_of: object | None) -> dict[str, Any]:
    """Read-only world readiness as of one economic cutoff.

    A default agency registered *after* the cutoff is never reported as
    existing at the cutoff.  Missing tables remain ``not_initialized``.
    """
    status = world_status()
    if as_of is None:
        try:
            when: datetime | None = economic_now()
        except Exception:
            when = None
    else:
        try:
            when = parse_time_utc(as_of, name="as_of")
        except ValueError:
            when = None
    issuer_at = _parse_created(status["default_agency"].get("issuer_registered_at"))
    reviewer_at = _parse_created(status["default_agency"].get("reviewer_registered_at"))
    issuer_registered = bool(when is not None and issuer_at is not None and issuer_at <= when)
    reviewer_registered = bool(when is not None and reviewer_at is not None and reviewer_at <= when)
    initialized_at_as_of = bool(
        status["schema_ready"] and issuer_registered and reviewer_registered
    )
    if not status["schema_ready"]:
        at_status = "not_initialized"
    elif initialized_at_as_of:
        at_status = "initialized"
    elif status["world_initialized"]:
        at_status = "before_world_initialization"
    else:
        at_status = "schema_ready"
    return {
        "status": at_status,
        "world_initialized": initialized_at_as_of,
        "issuer_registered_at_as_of": issuer_registered,
        "reviewer_registered_at_as_of": reviewer_registered,
        "as_of": _iso(when) if when is not None else None,
    }


# ---------------------------------------------------------------------------
# Explicit world/schema initialisation (write entry points)
# ---------------------------------------------------------------------------


def ensure_room_attestation_world(*, now: object | None = None) -> dict[str, Any]:
    """Explicitly initialise the room's default certification world.

    Called by room bootstrapping (``RoomEngine.initialize_db``) and by explicit
    old-room migration only.  Read paths never call this function.  All writes
    happen inside the real ``ensure_default_agency`` path; this wrapper only
    resolves the room economic instant, reports before/after state and verifies
    that no money was created.  Idempotent on repeated calls/reconnects.
    """
    now_dt, basis = resolve_economic_now(now)
    now_iso = _iso(now_dt)
    before = world_status()
    before_accounts = _read_accounts(DEFAULT_WORLD_ACCOUNTS)

    from ifrontier.services.attestation_services import AttestationService

    service = AttestationService(ensure_defaults=False)
    profiles = service.ensure_default_agency(now=now_dt)

    after = world_status()
    after_accounts = _read_accounts(DEFAULT_WORLD_ACCOUNTS)
    created_services: list[str] = []
    if before["default_agency"]["issuer"] != "registered":
        created_services.append(DEFAULT_ISSUER_SERVICE_ID)
    if before["default_agency"]["reviewer"] != "registered":
        created_services.append(DEFAULT_REVIEWER_SERVICE_ID)
    created_accounts = sorted(set(after_accounts) - set(before_accounts))
    idempotent = not created_services and not created_accounts

    balances: dict[str, float | None] = {}
    if table_exists("accounts"):
        for account_id in DEFAULT_WORLD_ACCOUNTS:
            try:
                row = get_connection().execute(
                    "SELECT cash FROM accounts WHERE account_id = ?", (account_id,)
                ).fetchone()
            except sqlite3.Error:
                row = None
            balances[account_id] = float(row["cash"]) if row is not None else None

    return {
        "ok": True,
        "status": "initialized" if after["world_initialized"] else after["status"],
        "now": now_iso,
        "time_basis": basis,
        "idempotent": idempotent,
        "created": {"services": created_services, "accounts": created_accounts},
        "before": before,
        "world": after,
        "default_agency": {
            "issuer": profiles.get("issuer"),
            "reviewer": profiles.get("reviewer"),
        },
        "default_account_balances": balances,
        "adapter_calls": 0,
        "funding": {
            "minted": 0.0,
            "transfers": 0,
            "note": "Default service accounts start at zero; bonds are funded only through real funding paths.",
        },
    }


def ensure_room_news_evidence_schema() -> dict[str, Any]:
    """Explicitly create/migrate the news-evidence schema (never called by reads)."""
    news_evidence_store.init_news_evidence_schema()
    status = news_evidence_schema_status()
    return {"ok": True, "schema": status}


def ensure_room_information_schema() -> dict[str, Any]:
    """Explicit old-room migration: attestation tables + news-evidence tables.

    Registers no default world by itself (call
    :func:`ensure_room_attestation_world` for that); useful for migrating an
    old room before deciding which agencies exist.  New rooms get the same
    schema from ``init_schema()``.
    """
    attestation_store.init_attestation_schema()
    news_evidence_store.init_news_evidence_schema()
    return {
        "ok": True,
        "attestation": attestation_schema_status(),
        "news_evidence": news_evidence_schema_status(),
    }


__all__ = [
    "DEFAULT_ISSUER_SERVICE_ID",
    "DEFAULT_REVIEWER_SERVICE_ID",
    "DEFAULT_WORLD_SERVICES",
    "DEFAULT_WORLD_ACCOUNTS",
    "ATTESTATION_TABLES",
    "NEWS_EVIDENCE_TABLES",
    "NOT_INITIALIZED_CAVEAT",
    "BEFORE_WORLD_INIT_CAVEAT",
    "resolve_economic_now",
    "schema_guard_module",
    "table_exists",
    "missing_tables",
    "schema_not_initialized_types",
    "is_schema_not_initialized_error",
    "attestation_schema_status",
    "news_evidence_schema_status",
    "world_status",
    "world_status_at_as_of",
    "ensure_room_attestation_world",
    "ensure_room_news_evidence_schema",
    "ensure_room_information_schema",
]
