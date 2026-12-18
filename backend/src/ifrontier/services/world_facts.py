"""Generic world-fact registry: identities, append-only truth versions and access.

This module owns the room-local world-fact records (``CANDIDATE`` ->
``OCCURRED`` / ``RETRACTED``) and the access rules that keep future candidates
and undisclosed occurrences away from public/player readers.  Corrections and
retractions append a new version; neither the old version nor an already
public report is rewritten.  Trusted receipt sources (contract/decision/
execution events) must name a real committed room event; market quotes, news
text, sentiment and guesses are rejected.

For compatibility the public facade is still ``ifrontier.services.world_facts``.
The implementation is split by responsibility:

* ``world_facts.py`` (this file) - registry core, record/retract, access base,
  service facade and lazy re-exports;
* ``world_facts_views.py`` - point-in-time internal/public views and queries
  (``get_fact``, ``get_fact_state``, ``list_visible_facts``, history);
* ``world_publication.py`` - approved public reports, news versions and
  deterministic publication progress;
* ``world_plot.py`` - plot candidates, premise re-evaluation and
  cancellation/deferral/substitution;
* ``world_market.py`` - read-only references to real matched trades.

``NewsTickEngine.tick`` calls ``advance_plot`` before scenario cards
(with ``news_tick`` importing the facade lazily); ``scenario_rules`` calls
``get_fact_state`` for the ``world_v1`` ``world_fact`` / ``excludes_world_fact``
conditions.  Nothing here edits ``schema.py``: tables are created lazily.
"""
from __future__ import annotations

import importlib
import json
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator
from uuid import NAMESPACE_URL, UUID, uuid5

from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.infra.sqlite import world_facts as wf_db
from ifrontier.infra.sqlite.db import (
    get_connection,
    is_transaction_active,
    savepoint,
    transaction,
)
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services.game_time import economic_now, parse_time_utc


STATUS_CANDIDATE = "CANDIDATE"
STATUS_UNDISCLOSED = "UNDISCLOSED"
STATUS_PUBLISHED = "PUBLISHED"
STATUS_RETRACTED = "RETRACTED"
STATUS_ABSENT = "ABSENT"
AUDIENCE_PUBLIC = "public"
AUDIENCE_PLAYER = "player"
AUDIENCE_INTERNAL = "internal"
AUDIENCE_HOST = "host"
PUBLIC_AUDIENCES = frozenset({AUDIENCE_PUBLIC, AUDIENCE_PLAYER})
INTERNAL_AUDIENCES = frozenset({AUDIENCE_INTERNAL, AUDIENCE_HOST})
SOURCE_HOST_EVENT = "HOST_EVENT"
SOURCE_CONTRACT_RECEIPT = "CONTRACT_RECEIPT"
SOURCE_DECISION_RECEIPT = "DECISION_RECEIPT"
SOURCE_EXECUTION_RECEIPT = "EXECUTION_RECEIPT"
TRUSTED_SOURCE_TYPES = frozenset(
    {
        SOURCE_HOST_EVENT,
        SOURCE_CONTRACT_RECEIPT,
        SOURCE_DECISION_RECEIPT,
        SOURCE_EXECUTION_RECEIPT,
    }
)
RECEIPT_SOURCE_TYPES = frozenset(
    {SOURCE_CONTRACT_RECEIPT, SOURCE_DECISION_RECEIPT, SOURCE_EXECUTION_RECEIPT}
)
RELATION_REPORTS = "REPORTS"
RELATION_CORRECTS = "CORRECTS"
RELATION_RETRACTS = "RETRACTS"
RELATION_CONTRADICTS = "CONTRADICTS"
PUBLICATION_RELATIONS = frozenset(
    {RELATION_REPORTS, RELATION_CORRECTS, RELATION_RETRACTS, RELATION_CONTRADICTS}
)
_AUTHORITATIVE_RELATIONS = frozenset(
    {RELATION_REPORTS, RELATION_CORRECTS, RELATION_RETRACTS}
)
_PUBLIC_NAMESPACE = uuid5(NAMESPACE_URL, "ifrontier:world-facts-public")
_PROGRESS_NAMESPACE = uuid5(NAMESPACE_URL, "ifrontier:world-facts-progress")
_RECEIPT_EVENT_MARKERS = (
    "contract.",
    "contract_",
    "trade.",
    "trade_",
    "settlement.",
    "settlement_",
)

class WorldFactError(ValueError):
    """Base class for rejected world-fact / plot operations."""


class WorldFactValidationError(WorldFactError):
    """Malformed fact, time, scope, source or report input."""


class WorldFactConflictError(WorldFactError):
    """An identity (fact/version/publication/candidate) was replayed differently."""


class WorldFactNotFoundError(WorldFactError):
    """The requested fact, version, publication or candidate does not exist."""


class WorldFactAccessError(WorldFactError):
    """A caller outside the authorized host scope asked for an internal view."""


class UntrustedWorldFactError(WorldFactError):
    """The caller supplied a source type that cannot establish a world fact."""


class InvalidWorldFactEvidenceError(WorldFactError):
    """A receipt-backed fact does not reference a real committed receipt/event."""


class WorldFactStateError(WorldFactError):
    """The requested transition is not valid for the current fact state."""


@dataclass(frozen=True)
class FactResult:
    """Outcome of an idempotent world-fact record/retract operation."""

    fact_key: str
    applied: bool
    idempotent: bool
    current_status: str
    record_id: str
    version: int
    fact: dict[str, Any]
    supersedes_record_id: str | None = None

def _require_aware(value: object, *, name: str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise WorldFactValidationError(f"{name} must be a timezone-aware ISO datetime") from exc
    else:
        raise WorldFactValidationError(f"{name} must be a timezone-aware datetime")
    if dt.tzinfo is None:
        raise WorldFactValidationError(f"{name} must be timezone-aware")
    return dt.astimezone(timezone.utc)


def _optional_time(value: object, *, name: str) -> datetime | None:
    return None if value is None else _require_aware(value, name=name)


def _resolve_now(now: object) -> datetime:
    return economic_now() if now is None else _require_aware(now, name="now")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_stored(value: object) -> datetime | None:
    if not value:
        return None
    try:
        return parse_time_utc(value)
    except ValueError:
        return None


def _normalize_fact_key(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WorldFactValidationError("fact_key is required")
    key = value.strip()
    if len(key) > 200:
        raise WorldFactValidationError("fact_key is too long")
    return key


def _normalize_label(value: object, *, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WorldFactValidationError(f"{name} is required")
    return value.strip()


def _normalize_scope(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise WorldFactValidationError("scope must be a sequence of non-empty strings")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise WorldFactValidationError("scope must be a sequence of non-empty strings")
        if item.strip() not in result:
            result.append(item.strip())
    return result


def _normalize_mapping(value: object, *, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise WorldFactValidationError(f"{name} must be a mapping")
    try:
        # Round-trip through canonical JSON so later comparisons are exact.
        return json.loads(wf_db.canonical_json(dict(value), name=name))
    except wf_db.WorldFactStoreError as exc:
        raise WorldFactValidationError(str(exc)) from exc


def _canonical(value: Any, *, name: str) -> str:
    try:
        return wf_db.canonical_json(value, name=name)
    except wf_db.WorldFactStoreError as exc:
        raise WorldFactValidationError(str(exc)) from exc


def _normalize_symbol(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WorldFactValidationError("symbol is required")
    return value.strip().upper()


def _normalize_audience(audience: object, observer: object = None) -> str:
    """Map an audience to ``public`` or ``internal`` and enforce host access.

    Public/player views never include candidates or undisclosed occurrences.
    An internal/host view requires a trusted caller (``observer`` omitted or a
    ``host:``/``system:`` identity); a player identity asking for an internal
    view is rejected instead of silently receiving a filtered answer.
    """
    raw = str(audience or AUDIENCE_PUBLIC).strip().lower()
    if raw in PUBLIC_AUDIENCES:
        return "public"
    if raw in INTERNAL_AUDIENCES:
        who = "" if observer is None else str(observer).strip().lower()
        if who == "" or who.startswith(("host:", "system:")):
            return "internal"
        raise WorldFactAccessError(
            "internal world-fact view requires a trusted host observer"
        )
    raise WorldFactValidationError("audience must be public, player, internal or host")


def public_fact_id(fact_key: str) -> str:
    """Stable opaque public identifier for one logical fact (no internal key)."""
    key = _normalize_fact_key(fact_key)
    return f"wfpub:{uuid5(_PUBLIC_NAMESPACE, f'fact:{key}')}"


@contextmanager
def _atomic() -> Iterator[Any]:
    conn = get_connection()
    if is_transaction_active():
        with savepoint(conn):
            yield conn
    else:
        with transaction() as tx:
            yield tx


def _ensure_schema() -> None:
    conn = get_connection()
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='world_fact_records'"
        ).fetchone()
    except sqlite3.OperationalError:
        exists = None
    if exists is None:
        wf_db.init_world_facts_schema()


def _lock_fact_write(conn: Any, fact_key: str) -> None:
    """First write in a fact transaction: take the SQLite writer lock."""
    conn.execute(
        "UPDATE world_fact_records SET version = version WHERE fact_key = ?",
        (str(fact_key),),
    )


def _lock_candidate_write(conn: Any, candidate_id: str) -> None:
    conn.execute(
        "UPDATE world_plot_candidates SET candidate_id = candidate_id WHERE candidate_id = ?",
        (str(candidate_id),),
    )


def _event_row(event_id: UUID | str) -> dict[str, Any] | None:
    try:
        row = get_connection().execute(
            "SELECT event_id, event_type, contract_id, payload_json FROM events WHERE event_id = ?",
            (str(event_id),),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return dict(row) if row is not None else None


def _event_exists(event_id: UUID | str) -> bool:
    return _event_row(event_id) is not None


def _event_payload(raw: Any) -> dict[str, Any]:
    return wf_db.parse_json_object(raw)


def _validate_source(
    source_type: object,
    source_ref: object,
    *,
    default_ref: str | None = None,
) -> tuple[str, str]:
    """Validate the source of an occurrence/candidate fact.

    Host-authored events need a stable host reference.  Receipt-backed facts
    (contract/decision/execution) must name an existing committed event in the
    room's event store; price moves, news text, sentiment and guesses are
    rejected outright.  This is the structural guard against inventing an
    operating event or a substitute transaction out of a market move.
    """
    if not isinstance(source_type, str) or not source_type.strip():
        raise WorldFactValidationError("source_type is required")
    normalized = source_type.strip().upper()
    if normalized not in TRUSTED_SOURCE_TYPES:
        raise UntrustedWorldFactError(
            f"source_type {source_type!r} cannot establish a world fact"
        )
    ref = source_ref.strip() if isinstance(source_ref, str) else ""
    if not ref:
        ref = (default_ref or "").strip()
    if not ref:
        raise WorldFactValidationError("source_ref is required")
    if normalized in RECEIPT_SOURCE_TYPES:
        row = _event_row(ref)
        if row is None:
            raise InvalidWorldFactEvidenceError(
                f"receipt source_ref {ref!r} does not name a committed event"
            )
        event_type = str(row["event_type"] or "").lower()
        is_receipt = any(marker in event_type for marker in _RECEIPT_EVENT_MARKERS)
        if not is_receipt:
            raise InvalidWorldFactEvidenceError(
                f"source event {ref!r} is not a contract/decision/execution receipt"
            )
        if normalized == SOURCE_CONTRACT_RECEIPT and not (
            "contract" in event_type or "settlement" in event_type
        ):
            raise InvalidWorldFactEvidenceError(
                "CONTRACT_RECEIPT must reference a contract or settlement event"
            )
        if normalized == SOURCE_DECISION_RECEIPT and not (
            "contract" in event_type or "rule" in event_type or "settlement" in event_type
        ):
            raise InvalidWorldFactEvidenceError(
                "DECISION_RECEIPT must reference a contract decision event"
            )
    return normalized, ref


def _record_content(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "record_id": row["record_id"],
        "fact_key": row["fact_key"],
        "version": int(row["version"]),
        "kind": row["kind"],
        "subject": row["subject"],
        "scope": wf_db.parse_json_list(row["scope_json"]),
        "record_status": row["status"],
        "occurred_at": row["occurred_at"],
        "planned_at": row["planned_at"],
        "recorded_at": row["recorded_at"],
        "source_type": row["source_type"],
        "source_ref": row["source_ref"],
        "attributes": wf_db.parse_json_object(row["attributes_json"]),
        "evidence": wf_db.parse_json_object(row["evidence_json"]),
        "supersedes_record_id": row["supersedes_record_id"],
        "relation": row["relation"],
    }


def _record_matches(
    row: Mapping[str, Any],
    *,
    status: str,
    kind: str,
    subject: str,
    occurred_at: str | None,
    planned_at: str | None,
    scope_json: str,
    attributes_json: str,
    evidence_json: str,
    source_type: str,
    source_ref: str,
) -> bool:
    return (
        str(row["status"]) == status
        and str(row["kind"]) == kind
        and str(row["subject"]) == subject
        and (row["occurred_at"] if row["occurred_at"] is not None else None) == occurred_at
        and (row["planned_at"] if row["planned_at"] is not None else None) == planned_at
        and str(row["scope_json"]) == scope_json
        and str(row["attributes_json"]) == attributes_json
        and str(row["evidence_json"]) == evidence_json
        and str(row["source_type"]) == source_type
        and str(row["source_ref"] or "") == source_ref
    )

def _append_event(
    event_store: SqliteEventStore,
    *,
    event_id: UUID,
    event_type: str,
    occurred_at: datetime,
    correlation_id: UUID | None,
    actor_id: str,
    payload: dict[str, Any],
) -> EventEnvelopeJson:
    envelope = EventEnvelopeJson(
        event_id=event_id,
        event_type=event_type,
        occurred_at=occurred_at,
        correlation_id=correlation_id,
        actor={"user_id": actor_id},
        payload=payload,
    )
    event_store.append(envelope)
    return envelope


def _single_fact(fact_key: str) -> dict[str, Any]:
    from ifrontier.services import world_facts_views

    view = world_facts_views._internal_view(fact_key)
    if view is None:
        raise WorldFactNotFoundError("world fact not found after write")
    return view


def _current_fact_state(fact_key: str) -> str:
    from ifrontier.services import world_facts_views

    return world_facts_views.get_fact_state(fact_key)


def record_candidate(
    fact_key: str,
    *,
    kind: str,
    subject: str,
    planned_at: datetime | str,
    scope: Sequence[str] | None = None,
    attributes: Mapping[str, Any] | None = None,
    evidence: Mapping[str, Any] | None = None,
    source_type: str = SOURCE_HOST_EVENT,
    source_ref: str | None = None,
    now: datetime | str | None = None,
) -> FactResult:
    """Register a future/undecided world fact as a ``CANDIDATE`` version."""
    key = _normalize_fact_key(fact_key)
    kind_s = _normalize_label(kind, name="kind")
    subject_s = _normalize_label(subject, name="subject")
    planned_dt = _require_aware(planned_at, name="planned_at")
    planned_iso = _iso(planned_dt)
    scope_list = _normalize_scope(scope)
    scope_json = _canonical(scope_list, name="scope")
    attrs = _normalize_mapping(attributes, name="attributes")
    attrs_json = _canonical(attrs, name="attributes")
    ev = _normalize_mapping(evidence, name="evidence")
    ev_json = _canonical(ev, name="evidence")
    now_dt = _resolve_now(now)
    recorded_iso = _iso(now_dt)
    src_type, src_ref = _validate_source(source_type, source_ref)

    _ensure_schema()
    with _atomic() as conn:
        _lock_fact_write(conn, key)
        records = wf_db.list_fact_records(key)
        latest = records[-1] if records else None
        for prior in records:
            if _record_matches(
                prior,
                status="CANDIDATE",
                kind=kind_s,
                subject=subject_s,
                occurred_at=None,
                planned_at=planned_iso,
                scope_json=scope_json,
                attributes_json=attrs_json,
                evidence_json=ev_json,
                source_type=src_type,
                source_ref=src_ref,
            ):
                return FactResult(
                    fact_key=key,
                    applied=False,
                    idempotent=True,
                    current_status=_current_fact_state(key),
                    record_id=str(prior["record_id"]),
                    version=int(prior["version"]),
                    fact=_single_fact(key),
                )
        if latest is None:
            version = 1
            relation = "NEW"
            supersedes = None
        elif latest["status"] == "CANDIDATE":
            raise WorldFactConflictError(
                "the same fact_key already has a different candidate version"
            )
        else:
            raise WorldFactConflictError(
                "fact_key is already resolved; a candidate cannot replace history"
            )
        record_id = f"wfrec:{uuid5(_PROGRESS_NAMESPACE, f'{key}:v{version}')}"
        wf_db.insert_fact_record(
            record_id=record_id,
            fact_key=key,
            version=version,
            kind=kind_s,
            subject=subject_s,
            scope_json=scope_json,
            status="CANDIDATE",
            occurred_at=None,
            planned_at=planned_iso,
            recorded_at=recorded_iso,
            source_type=src_type,
            source_ref=src_ref,
            attributes_json=attrs_json,
            evidence_json=ev_json,
            supersedes_record_id=supersedes,
            relation=relation,
        )
    return FactResult(
        fact_key=key,
        applied=True,
        idempotent=False,
        current_status=_current_fact_state(key),
        record_id=record_id,
        version=version,
        fact=_single_fact(key),
        supersedes_record_id=supersedes,
    )


def record_fact(
    fact_key: str,
    *,
    kind: str,
    subject: str,
    occurred_at: datetime | str,
    scope: Sequence[str] | None = None,
    attributes: Mapping[str, Any] | None = None,
    evidence: Mapping[str, Any] | None = None,
    source_type: str = SOURCE_HOST_EVENT,
    source_ref: str | None = None,
    corrects: bool = False,
    now: datetime | str | None = None,
) -> FactResult:
    """Record an occurrence; a correction appends a new version and keeps history.

    An occurrence may not be dated in the future relative to ``now``.  A
    candidate can be resolved into an occurrence; a retracted fact cannot be
    reopened under the same ``fact_key``.  Replaying the same content is
    idempotent; changing content without ``corrects=True`` is rejected.
    """
    key = _normalize_fact_key(fact_key)
    kind_s = _normalize_label(kind, name="kind")
    subject_s = _normalize_label(subject, name="subject")
    occurred_dt = _require_aware(occurred_at, name="occurred_at")
    occurred_iso = _iso(occurred_dt)
    now_dt = _resolve_now(now)
    if occurred_dt > now_dt:
        raise WorldFactValidationError(
            "occurred_at cannot be later than now; use record_candidate for future branches"
        )
    scope_list = _normalize_scope(scope)
    scope_json = _canonical(scope_list, name="scope")
    attrs = _normalize_mapping(attributes, name="attributes")
    attrs_json = _canonical(attrs, name="attributes")
    ev = _normalize_mapping(evidence, name="evidence")
    ev_json = _canonical(ev, name="evidence")
    recorded_iso = _iso(now_dt)
    src_type, src_ref = _validate_source(source_type, source_ref)

    _ensure_schema()
    with _atomic() as conn:
        _lock_fact_write(conn, key)
        records = wf_db.list_fact_records(key)
        latest = records[-1] if records else None
        # Replaying identical content (even after a later correction/retraction)
        # is idempotent and never rewrites history.
        for prior in records:
            if prior["status"] in {"OCCURRED", "RETRACTED"} and _record_matches(
                prior,
                status=prior["status"],
                kind=kind_s,
                subject=subject_s,
                occurred_at=occurred_iso,
                planned_at=prior["planned_at"],
                scope_json=scope_json,
                attributes_json=attrs_json,
                evidence_json=ev_json,
                source_type=src_type,
                source_ref=src_ref,
            ):
                return FactResult(
                    fact_key=key,
                    applied=False,
                    idempotent=True,
                    current_status=_current_fact_state(key),
                    record_id=str(prior["record_id"]),
                    version=int(prior["version"]),
                    fact=_single_fact(key),
                )
        if latest is not None and latest["status"] == "RETRACTED":
            raise WorldFactConflictError(
                "fact_key was retracted and cannot be reopened; record a new fact_key"
            )
        if latest is not None and latest["status"] == "CANDIDATE":
            version = int(latest["version"]) + 1
            relation = "RESOLVES_CANDIDATE"
            planned_iso = latest["planned_at"]
            supersedes = str(latest["record_id"])
        elif latest is None:
            version = 1
            relation = "NEW"
            planned_iso = None
            supersedes = None
        elif corrects:
            version = int(latest["version"]) + 1
            relation = "CORRECTION"
            planned_iso = latest["planned_at"]
            supersedes = str(latest["record_id"])
        else:
            raise WorldFactConflictError(
                "fact_key already occurred with different semantics; pass corrects=True to append a correction"
            )
        record_id = f"wfrec:{uuid5(_PROGRESS_NAMESPACE, f'{key}:v{version}')}"
        wf_db.insert_fact_record(
            record_id=record_id,
            fact_key=key,
            version=version,
            kind=kind_s,
            subject=subject_s,
            scope_json=scope_json,
            status="OCCURRED",
            occurred_at=occurred_iso,
            planned_at=planned_iso,
            recorded_at=recorded_iso,
            source_type=src_type,
            source_ref=src_ref,
            attributes_json=attrs_json,
            evidence_json=ev_json,
            supersedes_record_id=supersedes,
            relation=relation,
        )
    return FactResult(
        fact_key=key,
        applied=True,
        idempotent=False,
        current_status=_current_fact_state(key),
        record_id=record_id,
        version=version,
        fact=_single_fact(key),
        supersedes_record_id=supersedes,
    )


def retract_fact(
    fact_key: str,
    *,
    reason: str,
    attributes: Mapping[str, Any] | None = None,
    evidence: Mapping[str, Any] | None = None,
    source_type: str = SOURCE_HOST_EVENT,
    source_ref: str | None = None,
    now: datetime | str | None = None,
) -> FactResult:
    """Withdraw a candidate or an occurred fact by appending a ``RETRACTED`` version."""
    key = _normalize_fact_key(fact_key)
    reason_s = _normalize_label(reason, name="reason")
    now_dt = _resolve_now(now)
    recorded_iso = _iso(now_dt)
    attrs = {"reason": reason_s}
    attrs.update(_normalize_mapping(attributes, name="attributes"))
    attrs_json = _canonical(attrs, name="attributes")
    ev = _normalize_mapping(evidence, name="evidence")
    ev_json = _canonical(ev, name="evidence")
    src_type, src_ref = _validate_source(
        source_type, source_ref, default_ref=f"retract:{key}"
    )

    _ensure_schema()
    with _atomic() as conn:
        _lock_fact_write(conn, key)
        records = wf_db.list_fact_records(key)
        if not records:
            raise WorldFactNotFoundError("unknown world fact")
        latest = records[-1]
        if latest["status"] == "RETRACTED":
            if (
                str(latest["attributes_json"]) == attrs_json
                and str(latest["evidence_json"]) == ev_json
                and str(latest["source_type"]) == src_type
                and str(latest["source_ref"] or "") == src_ref
            ):
                return FactResult(
                    fact_key=key,
                    applied=False,
                    idempotent=True,
                    current_status=_current_fact_state(key),
                    record_id=str(latest["record_id"]),
                    version=int(latest["version"]),
                    fact=_single_fact(key),
                )
            raise WorldFactConflictError(
                "fact_key was already retracted with a different reason"
            )
        version = int(latest["version"]) + 1
        record_id = f"wfrec:{uuid5(_PROGRESS_NAMESPACE, f'{key}:v{version}')}"
        wf_db.insert_fact_record(
            record_id=record_id,
            fact_key=key,
            version=version,
            kind=str(latest["kind"]),
            subject=str(latest["subject"]),
            scope_json=str(latest["scope_json"]),
            status="RETRACTED",
            occurred_at=latest["occurred_at"],
            planned_at=latest["planned_at"],
            recorded_at=recorded_iso,
            source_type=src_type,
            source_ref=src_ref,
            attributes_json=attrs_json,
            evidence_json=ev_json,
            supersedes_record_id=str(latest["record_id"]),
            relation="RETRACTION",
        )
    return FactResult(
        fact_key=key,
        applied=True,
        idempotent=False,
        current_status=_current_fact_state(key),
        record_id=record_id,
        version=version,
        fact=_single_fact(key),
        supersedes_record_id=str(latest["record_id"]),
    )

class WorldFactsService:
    """Facade over the world-fact registry, views, reports, plot and market.

    The methods keep the original single-service API while delegating to the
    responsibility modules.  Public/player callers of the query methods only
    see approved reports; internal/host callers must be trusted (``observer``
    omitted or a ``host:``/``system:`` identity) and may see candidates.
    """

    def __init__(
        self,
        *,
        event_store: SqliteEventStore | None = None,
        news_service: Any = None,
        reactor: Any = None,
    ) -> None:
        self.event_store = event_store
        self.news_service = news_service
        self.reactor = reactor

    def record_candidate(self, fact_key: str, **kwargs: Any) -> FactResult:
        return record_candidate(fact_key, **kwargs)

    def record_fact(self, fact_key: str, **kwargs: Any) -> FactResult:
        return record_fact(fact_key, **kwargs)

    def retract_fact(self, fact_key: str, **kwargs: Any) -> FactResult:
        return retract_fact(fact_key, **kwargs)

    def publish_fact(self, fact_key: str, **kwargs: Any) -> Any:
        from ifrontier.services import world_publication

        kwargs.setdefault("event_store", self.event_store)
        kwargs.setdefault("news_service", self.news_service)
        kwargs.setdefault("reactor", self.reactor)
        return world_publication.publish_fact(fact_key, **kwargs)

    def register_candidate(self, **kwargs: Any) -> dict[str, Any]:
        from ifrontier.services import world_plot

        return world_plot.register_candidate(**kwargs)

    def evaluate_candidates(self, **kwargs: Any) -> list[dict[str, Any]]:
        from ifrontier.services import world_plot

        return world_plot.evaluate_candidates(**kwargs)

    def advance_plot(self, **kwargs: Any) -> dict[str, Any]:
        from ifrontier.services import world_plot

        kwargs.setdefault("event_store", self.event_store)
        kwargs.setdefault("news_service", self.news_service)
        return world_plot.advance_plot(**kwargs)

    def get_fact(self, fact_key: str, **kwargs: Any) -> dict[str, Any] | None:
        from ifrontier.services import world_facts_views

        return world_facts_views.get_fact(fact_key, **kwargs)

    def get_fact_state(self, fact_key: str, **kwargs: Any) -> str:
        from ifrontier.services import world_facts_views

        return world_facts_views.get_fact_state(fact_key, **kwargs)

    def list_visible_facts(self, **kwargs: Any) -> list[dict[str, Any]]:
        from ifrontier.services import world_facts_views

        return world_facts_views.list_visible_facts(**kwargs)

    def list_fact_history(self, fact_key: str, **kwargs: Any) -> list[dict[str, Any]]:
        from ifrontier.services import world_facts_views

        return world_facts_views.list_fact_history(fact_key, **kwargs)

    def list_public_reports(
        self, fact_key: str, **kwargs: Any
    ) -> list[dict[str, Any]]:
        from ifrontier.services import world_facts_views

        return world_facts_views.list_public_reports(fact_key, **kwargs)

    def build_market_reference(self, symbol: str, **kwargs: Any) -> dict[str, Any]:
        from ifrontier.services import world_market

        return world_market.build_market_reference(symbol, **kwargs)

# --- Lazy public re-exports (keeps the single-facade import contract) ----------

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "get_fact": ("world_facts_views", "get_fact"),
    "get_fact_state": ("world_facts_views", "get_fact_state"),
    "list_visible_facts": ("world_facts_views", "list_visible_facts"),
    "list_public_reports": ("world_facts_views", "list_public_reports"),
    "list_fact_history": ("world_facts_views", "list_fact_history"),
    "PublicationResult": ("world_publication", "PublicationResult"),
    "publish_fact": ("world_publication", "publish_fact"),
    "public_text_for_report": ("world_publication", "public_text_for_report"),
    "advance_plot": ("world_plot", "advance_plot"),
    "evaluate_candidates": ("world_plot", "evaluate_candidates"),
    "register_candidate": ("world_plot", "register_candidate"),
    "register_embedded_candidates": ("world_plot_instances", "register_embedded_candidates"),
    "exclusive_group_blocker": ("world_plot_instances", "exclusive_group_blocker"),
    "cancel_for_exclusive_group": ("world_plot_instances", "cancel_for_exclusive_group"),
    "EXCLUSIVE_GROUP_SELECTED": ("world_plot", "EXCLUSIVE_GROUP_SELECTED"),
    "list_plot_instances": (
        "ifrontier.infra.sqlite.world_plot_instances",
        "list_instances",
    ),
    "get_plot_instance": ("ifrontier.infra.sqlite.world_plot_instances", "get_instance"),
    "report_publication_state": ("world_publication", "report_publication_state"),
    "publication_report_broadcasted": (
        "world_publication",
        "publication_report_broadcasted",
    ),
    "PLOT_OUTCOME_EVENT": ("world_plot", "PLOT_OUTCOME_EVENT"),
    "MODE_CANCEL": ("world_plot", "MODE_CANCEL"),
    "MODE_DEFER": ("world_plot", "MODE_DEFER"),
    "MODE_SUBSTITUTE": ("world_plot", "MODE_SUBSTITUTE"),
    "CANDIDATE_MODES": ("world_plot", "CANDIDATE_MODES"),
    "PREMISE_FACT_OCCURRED": ("world_plot", "PREMISE_FACT_OCCURRED"),
    "PREMISE_FACT_NOT_OCCURRED": ("world_plot", "PREMISE_FACT_NOT_OCCURRED"),
    "PREMISE_FACT_PUBLISHED": ("world_plot", "PREMISE_FACT_PUBLISHED"),
    "PREMISE_COMPANY_STATE": ("world_plot", "PREMISE_COMPANY_STATE"),
    "PREMISE_COMPANY_NOT_EXITED": ("world_plot", "PREMISE_COMPANY_NOT_EXITED"),
    "PREMISE_TYPES": ("world_plot", "PREMISE_TYPES"),
    "DECISION_WAIT": ("world_plot", "DECISION_WAIT"),
    "DECISION_READY": ("world_plot", "DECISION_READY"),
    "DECISION_PREMISE_FAILED": ("world_plot", "DECISION_PREMISE_FAILED"),
    "DECISION_SUCCESS": ("world_plot", "DECISION_SUCCESS"),
    "DECISION_FAILURE": ("world_plot", "DECISION_FAILURE"),
    "DECISION_CANCELLED": ("world_plot", "DECISION_CANCELLED"),
    "DECISION_SUBSTITUTED": ("world_plot", "DECISION_SUBSTITUTED"),
    "DECISION_DEFERRED": ("world_plot", "DECISION_DEFERRED"),
    "build_market_reference": ("world_market", "build_market_reference"),
    "describe_market_reference": ("world_market", "describe_market_reference"),
    "_normalize_market_reference": ("world_market", "_normalize_market_reference"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name = target[0]
    if not module_name.startswith("ifrontier."):
        module_name = f"ifrontier.services.{module_name}"
    module = importlib.import_module(module_name)
    value = getattr(module, target[1])
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_EXPORTS))
