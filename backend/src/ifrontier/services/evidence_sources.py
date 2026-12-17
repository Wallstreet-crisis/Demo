"""Read-only evidence sources, adapter registry and shared primitives.

Design 18 E01/E02: a player may verify a limited fact about an explicit object,
period and knowledge cutoff only inside their current authorization.  This
module is the read-only access layer used by
:mod:`ifrontier.services.fact_verification` and its per-domain modules:

* bounded SELECT-only readers for events, ledger, rights, news and company
  tables.  Missing tables are never created here and surface as
  ``SourceUnavailable`` so callers can return ``RECORD_UNAVAILABLE``;
* the pluggable, lazily imported read-only adapters for the (separately owned)
  attestation and world-fact subsystems.

Canonical fact types/statuses, identity and authorization helpers, half-open
period normalization and provenance/result builders live in
:mod:`ifrontier.services.evidence_primitives` and are re-exported here so this
module remains the stable public import surface for callers.

Nothing in this module writes SQLite rows, appends events, advances a clock,
calls a model or performs an HTTP request.  The ``observer`` passed to the
public service must come from an authenticated server-side context (or from a
direct server-internal caller); a client-supplied body identity is not proof.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any, Callable, Mapping, Sequence

from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services.account_authority import (
    account_readable_by,
    normalize_account,
    normalize_identity,
)
from ifrontier.services.evidence_primitives import (
    SCHEMA_VERSION,
    FACT_ASSET_TRANSFER,
    FACT_ACCOUNT_PAYMENT,
    FACT_CONTRACT_EXECUTION,
    FACT_RIGHT_VALIDITY,
    FACT_RIGHT_USAGE,
    FACT_STATEMENT_ISSUED,
    FACT_NEWS_PUBLICATION,
    FACT_COMPANY_REGISTRATION,
    FACT_WORLD_EVENT,
    FACT_TYPES,
    STATUS_CONFIRMED,
    STATUS_CONFIRMED_NOT_OCCURRED,
    STATUS_CONFIRMED_NOT_VALID,
    STATUS_CHECKED_NOT_FOUND,
    STATUS_INSUFFICIENT,
    STATUS_RECORD_UNAVAILABLE,
    STATUS_UNAUTHORIZED,
    STATUS_NOT_YET_DUE,
    STATUS_UNSUPPORTED,
    STATUSES,
    MAX_LEDGER_ROWS,
    MAX_EVENT_ROWS,
    MAX_NEWS_VARIANTS,
    MAX_DELIVERY_ROWS,
    MAX_INVESTIGATE_LIMIT,
    MAX_LEDGER_RESOLUTION,
    _TERMINAL_CONTRACT_STATUSES,
    FactQueryError,
    SourceUnavailable,
    AdapterNotAvailable,
    identity_variants,
    identities_match,
    observer_key,
    is_public_observer,
    is_internal_observer,
    account_authorized,
    contract_authorized,
    canonical_json,
    _sha,
    parse_iso,
    resolve_as_of,
    iso,
    Period,
    normalize_period,
    make_provenance,
    make_coverage,
    _determination,
    build_result,
    denied_result,
)
from ifrontier.services.explanations.access import contract_readable_by
from ifrontier.services.game_time import economic_now, parse_time_utc

# ---------------------------------------------------------------------------
# Bounded read-only table access
# ---------------------------------------------------------------------------


def fetchall(sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
    try:
        return list(get_connection().execute(sql, tuple(params)).fetchall())
    except sqlite3.OperationalError as exc:
        raise SourceUnavailable(str(exc)) from exc


def fetchone(sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
    try:
        return get_connection().execute(sql, tuple(params)).fetchone()
    except sqlite3.OperationalError as exc:
        raise SourceUnavailable(str(exc)) from exc


class ContractRow:
    """sqlite row wrapper exposing the parsed attributes ``contract_readable_by`` expects."""

    def __init__(self, row: sqlite3.Row) -> None:
        self._row = row

    def _list(self, column: str) -> list[Any]:
        try:
            value = json.loads(self._row[column] or "[]")
        except (TypeError, ValueError, KeyError):
            return []
        return list(value) if isinstance(value, list) else []

    @property
    def parties(self) -> list[Any]:
        return self._list("parties_json")

    @property
    def required_signers(self) -> list[Any]:
        return self._list("required_signers_json")

    @property
    def invited_parties(self) -> list[Any]:
        return self._list("invited_parties_json")

    @property
    def signed_parties(self) -> list[Any]:
        return self._list("signed_parties_json")

    def __getitem__(self, key: str) -> Any:
        return self._row[key]

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self._row[key]
        except (KeyError, IndexError):
            return default

    def __getattr__(self, name: str) -> Any:
        try:
            return self._row[name]
        except (KeyError, IndexError) as exc:
            raise AttributeError(name) from exc


def fetch_contract(contract_id: str) -> ContractRow | None:
    try:
        row = get_connection().execute(
            "SELECT * FROM contracts WHERE contract_id = ? LIMIT 1", (str(contract_id),)
        ).fetchone()
    except sqlite3.OperationalError as exc:
        raise SourceUnavailable(str(exc)) from exc
    return ContractRow(row) if row is not None else None


def table_exists(name: str) -> bool:
    """Read-only sqlite_master probe so fact queries never create plugin schema."""
    try:
        row = get_connection().execute(
            "SELECT 1 AS ok FROM sqlite_master WHERE type='table' AND name=?", (str(name),)
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None


def logical_event_type(raw: object) -> str:
    text = str(raw or "").strip()
    def _normalise(name: str) -> str:
        # ``CONTRACT_RULE_EXECUTED`` -> ``contract.rule_executed`` (first
        # underscore is the namespace separator; later ones are part of the
        # canonical name).
        low = name.lower()
        return low.replace("_", ".", 1)

    if text.startswith("EventType."):
        return _normalise(text[len("EventType.") :])
    if text and text.upper() == text and "_" in text:
        return _normalise(text)
    return text.lower()


def normalize_event_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    try:
        payload = json.loads(data.get("payload_json") or "{}")
    except (TypeError, ValueError):
        payload = {}
    try:
        actor = json.loads(data.get("actor_json") or "{}")
    except (TypeError, ValueError):
        actor = {}
    return {
        "event_id": str(data.get("event_id") or ""),
        "event_type": str(data.get("event_type") or ""),
        "logical_type": logical_event_type(data.get("event_type")),
        "occurred_at": str(data.get("occurred_at") or ""),
        "contract_id": data.get("contract_id"),
        "payload": payload if isinstance(payload, dict) else {},
        "actor": actor if isinstance(actor, dict) else {},
    }


_EVENT_COLUMNS = (
    "event_id, event_type, occurred_at, correlation_id, causation_id, "
    "payload_json, actor_json, contract_id"
)
_CONTRACT_SETTLEMENT_TYPES = (
    "contract.rule_executed",
    "contract.settled",
    "contract.defaulted",
    "EventType.CONTRACT_RULE_EXECUTED",
    "EventType.CONTRACT_SETTLED",
    "EventType.CONTRACT_DEFAULTED",
)
_BROADCAST_TYPE_MARKS = ("news.broadcasted", "EventType.NEWS_BROADCASTED")
_DELIVERED_TYPE_MARKS = ("news.delivered", "EventType.NEWS_DELIVERED")


def contract_events(contract_id: str, *, limit: int = MAX_EVENT_ROWS) -> tuple[list[dict[str, Any]], bool]:
    rows = fetchall(
        f"SELECT {_EVENT_COLUMNS} FROM events WHERE contract_id = ? "
        "ORDER BY occurred_at ASC, rowid ASC LIMIT ?",
        (str(contract_id), int(limit) + 1),
    )
    truncated = len(rows) > limit
    return [normalize_event_row(r) for r in rows[:limit]], truncated


def event_by_id(event_id: str) -> dict[str, Any] | None:
    row = fetchone(
        f"SELECT {_EVENT_COLUMNS} FROM events WHERE event_id = ? LIMIT 1", (str(event_id),)
    )
    return normalize_event_row(row) if row is not None else None


def events_by_settlement_id(settlement_event_id: str, *, limit: int = 4) -> list[dict[str, Any]]:
    marks = ",".join("?" for _ in _CONTRACT_SETTLEMENT_TYPES)
    rows = fetchall(
        f"SELECT {_EVENT_COLUMNS} FROM events WHERE event_type IN ({marks}) "
        "AND json_extract(payload_json, '$.settlement_event_id') = ? "
        "ORDER BY occurred_at ASC, rowid ASC LIMIT ?",
        (*_CONTRACT_SETTLEMENT_TYPES, str(settlement_event_id), int(limit)),
    )
    return [normalize_event_row(r) for r in rows]


def broadcasts_for_variant(variant_id: str, *, as_of: datetime | None = None) -> list[dict[str, Any]]:
    marks = ",".join("?" for _ in _BROADCAST_TYPE_MARKS)
    sql = (
        f"SELECT {_EVENT_COLUMNS} FROM events WHERE event_type IN ({marks}) "
        "AND json_extract(payload_json, '$.variant_id') = ?"
    )
    params: list[Any] = [*_BROADCAST_TYPE_MARKS, str(variant_id)]
    if as_of is not None:
        sql += " AND occurred_at <= ?"
        params.append(iso(as_of))
    sql += " ORDER BY occurred_at ASC, rowid ASC LIMIT 50"
    return [normalize_event_row(r) for r in fetchall(sql, params)]


def deliveries_for_variants(
    variant_ids: Sequence[str], recipients: Sequence[str], *, limit: int = MAX_DELIVERY_ROWS
) -> list[dict[str, Any]]:
    vids = [str(v) for v in variant_ids if v]
    tos = [normalize_identity(r) for r in recipients if normalize_identity(r)]
    if not vids or not tos:
        return []
    vmarks = ",".join("?" for _ in vids)
    tmarks = ",".join("?" for _ in tos)
    rows = fetchall(
        "SELECT delivery_id, card_id, variant_id, to_player_id, from_actor_id, "
        "visibility_level, delivery_reason, delivered_at FROM news_deliveries "
        f"WHERE variant_id IN ({vmarks}) AND lower(to_player_id) IN ({tmarks}) "
        "ORDER BY rowid ASC LIMIT ?",
        (*vids, *tos, int(limit)),
    )
    return [dict(r) for r in rows]


def delivery_event_for_delivery(delivery_id: str) -> dict[str, Any] | None:
    marks = ",".join("?" for _ in _DELIVERED_TYPE_MARKS)
    rows = fetchall(
        f"SELECT {_EVENT_COLUMNS} FROM events WHERE event_type IN ({marks}) "
        "AND json_extract(payload_json, '$.delivery_id') = ? "
        "ORDER BY occurred_at ASC, rowid ASC LIMIT 1",
        (*_DELIVERED_TYPE_MARKS, str(delivery_id)),
    )
    return normalize_event_row(rows[0]) if rows else None


def ledger_entries_for_account(account_id: str, *, limit: int = MAX_LEDGER_ROWS) -> tuple[list[dict[str, Any]], bool]:
    rows = fetchall(
        "SELECT entry_id, account_id, asset_type, symbol, delta, event_id, created_at "
        "FROM ledger_entries WHERE account_id = ? ORDER BY rowid DESC LIMIT ?",
        (normalize_account(account_id), int(limit) + 1),
    )
    truncated = len(rows) > limit
    out = [dict(r) for r in reversed(rows[:limit])]
    return out, truncated


def ledger_entries_for_event(event_id: str, *, limit: int = 500) -> list[dict[str, Any]]:
    rows = fetchall(
        "SELECT entry_id, account_id, asset_type, symbol, delta, event_id, created_at "
        "FROM ledger_entries WHERE event_id = ? ORDER BY rowid ASC LIMIT ?",
        (str(event_id), int(limit)),
    )
    return [dict(r) for r in rows]


class LedgerTimeResolver:
    """Resolve a ledger entry's logical occurrence time through the event that
    authorized it (trade event id or contract settlement_event_id).

    Older one-sided ledger writes (e.g. some ``spend_cash`` callers) carry a
    random event id with no stored event.  Those stay unresolved instead of
    silently using the wall-clock ``created_at`` as if it were room logic time;
    fact queries degrade coverage when unresolved entries could affect the
    answer.  Bounded by ``MAX_LEDGER_RESOLUTION`` distinct event ids per call.
    """

    def __init__(self) -> None:
        self._cache: dict[str, tuple[datetime | None, str | None, dict[str, Any] | None]] = {}
        self.unresolved_events = 0

    def resolve(self, event_id: str) -> tuple[datetime | None, str | None, dict[str, Any] | None]:
        key = str(event_id)
        if key in self._cache:
            return self._cache[key]
        if len(self._cache) >= MAX_LEDGER_RESOLUTION:
            self.unresolved_events += 1
            return None, None, None
        ev = event_by_id(key)
        if ev is not None:
            result = (parse_iso(ev["occurred_at"]), "event", ev)
        else:
            matches = events_by_settlement_id(key, limit=1)
            if matches:
                ev = matches[0]
                result = (parse_iso(ev["occurred_at"]), "contract_settlement", ev)
            else:
                result = (None, None, None)
        self._cache[key] = result
        if result[0] is None:
            self.unresolved_events += 1
        return result


def right_row(credential_id: str) -> dict[str, Any] | None:
    row = fetchone("SELECT * FROM rights WHERE credential_id = ? LIMIT 1", (str(credential_id),))
    return dict(row) if row is not None else None


def right_events(credential_id: str, *, limit: int = 500) -> list[dict[str, Any]]:
    rows = fetchall(
        "SELECT * FROM right_events WHERE credential_id = ? ORDER BY rowid ASC LIMIT ?",
        (str(credential_id), int(limit)),
    )
    return [dict(r) for r in rows]


def news_card(card_id: str) -> dict[str, Any] | None:
    row = fetchone(
        "SELECT * FROM news WHERE card_id = ? AND variant_id IS NULL LIMIT 1", (str(card_id),)
    )
    return dict(row) if row is not None else None


def news_variant(variant_id: str) -> dict[str, Any] | None:
    row = fetchone("SELECT * FROM news WHERE variant_id = ? LIMIT 1", (str(variant_id),))
    return dict(row) if row is not None else None


def news_variants(card_id: str, *, limit: int = MAX_NEWS_VARIANTS) -> tuple[list[dict[str, Any]], bool]:
    rows = fetchall(
        "SELECT * FROM news WHERE card_id = ? AND variant_id IS NOT NULL "
        "ORDER BY COALESCE(published_at, created_at) ASC, rowid ASC LIMIT ?",
        (str(card_id), int(limit) + 1),
    )
    truncated = len(rows) > limit
    return [dict(r) for r in rows[:limit]], truncated


def news_owner(card_id: str, observer: object) -> bool:
    variants = identity_variants(observer) or {""}
    marks = ",".join("?" for _ in variants)
    row = fetchone(
        f"SELECT 1 AS ok FROM news_ownership WHERE card_id = ? AND lower(user_id) IN ({marks}) LIMIT 1",
        (str(card_id), *sorted(variants)),
    )
    return row is not None


def company_history(symbol: str) -> list[dict[str, Any]]:
    rows = fetchall(
        "SELECT * FROM company_history WHERE symbol = ? ORDER BY seq ASC", (str(symbol).upper(),)
    )
    return [dict(r) for r in rows]


def company_fact_rows(symbol: str, *, limit: int = 1000) -> list[dict[str, Any]]:
    rows = fetchall(
        "SELECT *, rowid AS fact_rowid FROM company_facts WHERE symbol = ? "
        "ORDER BY occurred_at ASC, recorded_at ASC, rowid ASC LIMIT ?",
        (str(symbol).upper(), int(limit)),
    )
    return [dict(r) for r in rows]


def company_disclosure_rows(symbol: str, *, limit: int = 1000) -> list[dict[str, Any]]:
    rows = fetchall(
        "SELECT *, rowid AS disclosure_rowid FROM company_disclosures WHERE symbol = ? "
        "ORDER BY disclosed_at ASC, occurred_at ASC, rowid ASC LIMIT ?",
        (str(symbol).upper(), int(limit)),
    )
    return [dict(r) for r in rows]


def disclosure_publication_state(disclosure_id: str) -> dict[str, Any]:
    """Whether an approved disclosure has a public news version/broadcast.

    Reads the deterministic ``disclosure.emitted`` marker first (the same
    progress key company_news uses), falling back to the public card tag.  It
    never treats a private inbox delivery as public.
    """
    marker = None
    try:
        rows = fetchall(
            "SELECT payload_json FROM events WHERE event_type IN "
            "('disclosure.emitted', 'EventType.DISCLOSURE_EMITTED') "
            "AND json_extract(payload_json, '$.disclosure_id') = ? LIMIT 1",
            (str(disclosure_id),),
        )
        if rows:
            marker = json.loads(rows[0]["payload_json"] or "{}")
    except (SourceUnavailable, TypeError, ValueError):
        marker = None
    card_id = str(marker.get("card_id") or "") if isinstance(marker, dict) else ""
    variant_id = str(marker.get("variant_id") or "") if isinstance(marker, dict) else ""
    if not variant_id:
        try:
            rows = fetchall(
                "SELECT card_id FROM news WHERE variant_id IS NULL "
                "AND tags_json LIKE ? ORDER BY rowid ASC LIMIT 1",
                (f"%{company_disclosure_tag(disclosure_id)}%",),
            )
            if rows:
                card_id = str(rows[0]["card_id"])
                variants, _ = news_variants(card_id, limit=MAX_NEWS_VARIANTS)
                if variants:
                    variant_id = str(variants[0].get("variant_id") or "")
        except SourceUnavailable:
            pass
    broadcasts = broadcasts_for_variant(variant_id) if variant_id else []
    first = broadcasts[0] if broadcasts else None
    return {
        "marker_present": bool(marker),
        "card_id": card_id or None,
        "variant_id": variant_id or None,
        "broadcast": bool(first),
        "broadcast_at": parse_iso(first["occurred_at"]) if first else None,
    }


def company_disclosure_tag(disclosure_id: str) -> str:
    return f"company_disclosure:{disclosure_id}"


# ---------------------------------------------------------------------------
# Pluggable adapters (lazy import / explicit registration)
# ---------------------------------------------------------------------------

#: fact_type -> callable(request: dict) -> result fragment (see fact_verification)
_ADAPTERS: dict[str, Callable[[dict[str, Any]], Mapping[str, Any]]] = {}

WORLD_FACTS_MODULE = "ifrontier.services.world_facts"
WORLD_FACTS_FUNCTIONS = (
    "get_fact",
    "get_fact_state",
    "list_visible_facts",
    "list_fact_history",
)
ATTESTATION_MODULES = (
    "ifrontier.services.attestation_services",
    "ifrontier.services.attestation_registry",
)
ATTESTATION_FUNCTIONS = (
    "get_claim",
    "list_claims",
    "get_case",
    "get_service",
)


def register_adapter(fact_type: str, adapter: Callable[[dict[str, Any]], Mapping[str, Any]]) -> None:
    """Register/replace an explicit read-only adapter for one plugin fact type."""
    if fact_type not in {FACT_STATEMENT_ISSUED, FACT_WORLD_EVENT}:
        raise FactQueryError(f"adapter is only supported for plugin fact types, not {fact_type!r}")
    if not callable(adapter):
        raise FactQueryError("adapter must be callable")
    _ADAPTERS[fact_type] = adapter


def unregister_adapter(fact_type: str) -> None:
    _ADAPTERS.pop(fact_type, None)


def registered_adapters() -> dict[str, str]:
    return {key: getattr(fn, "__name__", type(fn).__name__) for key, fn in _ADAPTERS.items()}


def run_adapter(fact_type: str, request: dict[str, Any]) -> Mapping[str, Any]:
    """Invoke the registered or lazily imported adapter, or raise AdapterNotAvailable."""
    adapter = _ADAPTERS.get(fact_type)
    if adapter is not None:
        result = adapter(dict(request))
        if not isinstance(result, Mapping):
            raise AdapterNotAvailable({"reason": "adapter_returned_non_mapping", "fact_type": fact_type})
        return result
    if fact_type == FACT_WORLD_EVENT:
        return _world_fact_adapter(request)
    if fact_type == FACT_STATEMENT_ISSUED:
        return _attestation_adapter(request)
    raise AdapterNotAvailable({"fact_type": fact_type, "reason": "no_adapter"})


def _plugin_info(fact_type: str) -> dict[str, Any]:
    if fact_type == FACT_WORLD_EVENT:
        return {
            "fact_type": fact_type,
            "adapter": "world_facts",
            "module": WORLD_FACTS_MODULE,
            "functions": list(WORLD_FACTS_FUNCTIONS),
            "status": "adapter_not_available",
        }
    return {
        "fact_type": fact_type,
        "adapter": "attestation_registry",
        "modules": list(ATTESTATION_MODULES),
        "functions": list(ATTESTATION_FUNCTIONS),
        "status": "adapter_not_available",
    }


def _import_module(name: str) -> Any | None:
    try:
        __import__(name)
    except Exception:
        return None
    import sys

    return sys.modules.get(name)


def _world_fact_adapter(request: dict[str, Any]) -> Mapping[str, Any]:
    module = _import_module(WORLD_FACTS_MODULE)
    if module is None or not hasattr(module, "get_fact"):
        raise AdapterNotAvailable(_plugin_info(FACT_WORLD_EVENT))
    if not (table_exists("world_fact_records") and table_exists("world_fact_publications")):
        raise AdapterNotAvailable({
            **_plugin_info(FACT_WORLD_EVENT),
            "status": "schema_not_initialized",
            "reason": "plugin_schema_not_initialized",
        })
    try:
        state_fn = getattr(module, "get_fact_state", None)
        get_fn = getattr(module, "get_fact", None)
        fact_key = str(request["fact_key"])
        as_of = request["as_of"]
        internal = bool(request.get("internal"))
        states: dict[str, Any] = {}
        if internal:
            if callable(state_fn):
                states["state"] = state_fn(fact_key, as_of=as_of, audience="internal")
            detail = get_fn(fact_key, audience="internal", as_of=as_of) if callable(get_fn) else None
        else:
            detail = get_fn(fact_key, audience="public", as_of=as_of) if callable(get_fn) else None
            if callable(state_fn):
                try:
                    states["state"] = state_fn(fact_key, as_of=as_of, audience="public")
                except Exception:
                    states["state"] = None
        return {"_adapter": "world_facts", "state": states.get("state"), "fact": detail}
    except AdapterNotAvailable:
        raise
    except Exception as exc:  # keep other fact types working if plugin errors
        exc_name = type(exc).__name__
        if any(token in exc_name for token in ("Access", "Unauthorized", "Forbidden", "NotFound")):
            return {"_adapter": "world_facts", "not_found": True, "denied": True}
        raise AdapterNotAvailable({**_plugin_info(FACT_WORLD_EVENT), "error": str(exc)}) from exc


def _load_attestation() -> tuple[Any, Any] | None:
    registry_mod = _import_module("ifrontier.services.attestation_registry")
    service_mod = _import_module("ifrontier.services.attestation_services")
    if registry_mod is None and service_mod is None:
        return None
    service = None
    # Prefer the pure registry reader: AttestationService() defaults to
    # registering the default agency, which would be a write during a fact read.
    if registry_mod is not None and hasattr(registry_mod, "AttestationRegistry"):
        try:
            service = registry_mod.AttestationRegistry()
        except Exception:
            service = None
    if service is None and service_mod is not None and hasattr(service_mod, "AttestationService"):
        try:
            service = service_mod.AttestationService(ensure_defaults=False)
        except TypeError:
            try:
                service = service_mod.AttestationService()
            except Exception:
                service = None
        except Exception:
            service = None
    if service is None and registry_mod is not None and hasattr(registry_mod, "AttestationService"):
        try:
            service = registry_mod.AttestationService(ensure_defaults=False)
        except Exception:
            service = None
    return (service, registry_mod) if service is not None or registry_mod is not None else None


def _attestation_adapter(request: dict[str, Any]) -> Mapping[str, Any]:
    loaded = _load_attestation()
    if loaded is None:
        raise AdapterNotAvailable(_plugin_info(FACT_STATEMENT_ISSUED))
    if not (table_exists("attestation_claims") and table_exists("attestation_cases")):
        raise AdapterNotAvailable({
            **_plugin_info(FACT_STATEMENT_ISSUED),
            "status": "schema_not_initialized",
            "reason": "plugin_schema_not_initialized",
        })
    service, registry_mod = loaded
    observer = request.get("observer")
    # Internal system readers use the registry's trusted internal read (None).
    read_observer = None if request.get("internal") else observer
    as_of = request["as_of"]
    contract_id = request.get("via_contract_id")
    claim_id = request.get("claim_id")
    case_id = request.get("case_id")
    try:
        if service is None:
            raise AdapterNotAvailable(_plugin_info(FACT_STATEMENT_ISSUED))
        if claim_id:
            claim = service.get_claim(read_observer, claim_id, as_of=as_of, contract_id=contract_id)
            return {"_adapter": "attestation", "claims": [claim] if claim else []}
        if case_id:
            claims = service.list_claims(read_observer, case_id, as_of=as_of)
            return {"_adapter": "attestation", "claims": list(claims or [])}
        lister = getattr(service, "list_claims_by_issuer", None) or getattr(
            service, "list_claims_for_issuer", None
        )
        if callable(lister):
            principal = request.get("principal")
            claims = lister(read_observer, principal, as_of=as_of)
            return {"_adapter": "attestation", "claims": list(claims or [])}
        raise AdapterNotAvailable({**_plugin_info(FACT_STATEMENT_ISSUED), "reason": "target_requires_claim_or_case"})
    except AdapterNotAvailable:
        raise
    except Exception as exc:
        # The attestation registry uses a generic not-found error for both
        # missing and unauthorized claims; fold it into a single marker.
        exc_name = type(exc).__name__
        if "NotFound" in exc_name or "Unauthorized" in exc_name or "Access" in exc_name:
            return {"_adapter": "attestation", "not_found": True, "generic": True}
        raise AdapterNotAvailable({**_plugin_info(FACT_STATEMENT_ISSUED), "error": str(exc)}) from exc
