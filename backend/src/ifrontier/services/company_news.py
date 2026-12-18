"""Controlled publication of approved company disclosures into the news feed.

This module is a narrow adapter between :mod:`ifrontier.services.company_facts`
and :class:`ifrontier.services.news.NewsService`.  It deliberately has no state
of its own and never reads ``company_facts`` as a publication source:

* internal facts stay private until an authorized caller records an approved
  public projection with :func:`company_facts.approve_company_disclosure`;
* only disclosures whose ``disclosed_at`` and ``occurred_at`` are not later
  than the caller's logical ``now`` are published;
* the public version contains only the approved public projection fields
  (``disclosure_id``, ``symbol``, ``state``, ``reason``, ``occurred_at``,
  ``disclosed_at``); internal evidence, issuer binding, source type, recording
  time and approver never enter the public card, text or truth payload;
* each ``disclosure_id`` has one public version.  Progress is keyed by that
  business ID and stored in the existing event store: a deterministic
  ``disclosure.emitted`` event names the card/variant, and the existing
  ``news.broadcasted`` event plus a stable correlation ID make card creation,
  broadcasting and the one-time common-bot reaction retry-safe without a new
  message framework.

The production caller is :class:`ifrontier.services.news_tick.NewsTickEngine`,
which invokes :func:`publish_ready_company_disclosures` once per room tick with
the room's logical clock snapshot and the existing common-bot emergency runner
as the reaction callback.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterator
from uuid import NAMESPACE_URL, UUID, uuid5

from ifrontier.core.logger import get_logger
from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite import companies
from ifrontier.infra.sqlite.db import (
    get_connection,
    is_transaction_active,
    savepoint,
    transaction,
)
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services import company_facts
from ifrontier.services.game_time import economic_now, parse_time_utc
from ifrontier.services.news import NewsService

_log = get_logger(__name__)

COMPANY_DISCLOSURE_KIND = "DISCLOSURE"
COMPANY_DISCLOSURE_TAG = "company_disclosure"
COMPANY_DISCLOSURE_CHANNEL = "GLOBAL_MANDATORY"
COMPANY_DISCLOSURE_ACTOR = "system"

#: Deterministic marker for the public version created for one disclosure.
COMPANY_DISCLOSURE_EMITTED_EVENT = str(EventType.DISCLOSURE_EMITTED)
#: Narrow internal progress marker for the one-time public reaction.
COMPANY_DISCLOSURE_REACTED_EVENT = "company.disclosure.reacted"

STATUS_PUBLISHED = "PUBLISHED"
STATUS_ALREADY_PUBLISHED = "ALREADY_PUBLISHED"
STATUS_BROADCAST_FAILED = "BROADCAST_FAILED"
STATUS_REACTION_FAILED = "REACTION_FAILED"
STATUS_FAILED = "FAILED"
STATUS_INVALID = "INVALID"

_BROADCAST_EVENT_TYPES = ("news.broadcasted", "EventType.NEWS_BROADCASTED")
_REACTION_EVENT_TYPES = (
    "ai.commonbot.decision",
    str(EventType.AI_COMMONBOT_DECISION),
    "trade.intent_submitted",
    str(EventType.TRADE_INTENT_SUBMITTED),
)
_PUBLIC_FIELDS = (
    "disclosure_id",
    "symbol",
    "state",
    "reason",
    "occurred_at",
    "disclosed_at",
)
_PUBLICATION_NAMESPACE = uuid5(NAMESPACE_URL, "ifrontier:company-news")

Reactor = Callable[[EventEnvelopeJson], Any]


@dataclass(frozen=True)
class CompanyDisclosurePublication:
    """Outcome of one disclosure publication attempt."""

    disclosure_id: str
    symbol: str
    state: str
    status: str
    card_id: str | None = None
    variant_id: str | None = None
    public_payload: dict[str, str] | None = None
    broadcast_event: EventEnvelopeJson | None = None
    events: tuple[EventEnvelopeJson, ...] = ()
    reacted: bool = False
    error: str | None = None


def publication_correlation_id(disclosure_id: str) -> UUID:
    """Stable correlation ID shared by the card, variant, broadcast and bots."""
    return uuid5(_PUBLICATION_NAMESPACE, f"{disclosure_id}:correlation")


def publication_event_id(disclosure_id: str) -> UUID:
    """Deterministic event ID for the public-version progress marker."""
    return uuid5(_PUBLICATION_NAMESPACE, f"{disclosure_id}:published")


def reaction_event_id(disclosure_id: str) -> UUID:
    """Deterministic event ID for the one-time reaction progress marker."""
    return uuid5(_PUBLICATION_NAMESPACE, f"{disclosure_id}:reacted")


def disclosure_tag(disclosure_id: str) -> str:
    return f"{COMPANY_DISCLOSURE_TAG}:{disclosure_id}"


def public_text_for_disclosure(projection: Mapping[str, str]) -> str:
    """Render a public news text using only approved public projection fields."""
    return (
        f"Company disclosure {projection['disclosure_id']} for {projection['symbol']}: "
        f"operating state {projection['state']}. {projection['reason']} "
        f"(occurred_at {projection['occurred_at']}; "
        f"disclosed_at {projection['disclosed_at']})"
    )


def _public_projection(disclosure: Mapping[str, Any]) -> dict[str, str]:
    """Copy exactly the public projection fields, rejecting incomplete rows."""
    if not isinstance(disclosure, Mapping):
        raise ValueError("company disclosure must be a mapping")
    projection: dict[str, str] = {}
    for field in _PUBLIC_FIELDS:
        value = disclosure.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"disclosure is missing public field {field}")
        projection[field] = value
    return projection


def _public_truth_payload(projection: Mapping[str, str]) -> dict[str, Any]:
    """Only public fields plus the news kind; no internal evidence or binding."""
    payload: dict[str, Any] = {field: projection[field] for field in _PUBLIC_FIELDS}
    payload["kind"] = COMPANY_DISCLOSURE_KIND
    return payload


def _is_due(projection: Mapping[str, str], as_of: datetime) -> bool:
    disclosed = parse_time_utc(projection["disclosed_at"], name="disclosed_at")
    occurred = parse_time_utc(projection["occurred_at"], name="occurred_at")
    return disclosed <= as_of and occurred <= as_of


@contextmanager
def _atomic_company_news() -> Iterator[Any]:
    """Join an outer transaction or open one for the publication step."""
    conn = get_connection()
    if is_transaction_active():
        with savepoint(conn):
            yield conn
    else:
        with transaction() as tx:
            yield tx


def _json_object(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _optional_uuid(value: Any) -> UUID | None:
    if value in (None, ""):
        return None
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None


def _load_marker_from_conn(
    conn: Any, event_id: UUID, *, disclosure_id: str
) -> dict[str, Any] | None:
    """Read the deterministic publication marker, if it was already committed."""
    try:
        row = conn.execute(
            "SELECT event_id, payload_json FROM events WHERE event_id = ?",
            (str(event_id),),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    payload = _json_object(row["payload_json"])
    if str(payload.get("disclosure_id") or "") != disclosure_id:
        raise ValueError("publication marker does not belong to this disclosure")
    return payload


def _load_marker(event_id: UUID, *, disclosure_id: str) -> dict[str, Any] | None:
    try:
        conn = get_connection()
    except sqlite3.OperationalError:
        return None
    return _load_marker_from_conn(conn, event_id, disclosure_id=disclosure_id)


def _event_from_row(row: Any, *, fallback_at: datetime) -> EventEnvelopeJson | None:
    try:
        event_id = UUID(str(row["event_id"]))
    except (TypeError, ValueError):
        return None
    try:
        occurred_at = parse_time_utc(row["occurred_at"], name="occurred_at")
    except ValueError:
        occurred_at = fallback_at
    actor = _json_object(row["actor_json"]) if row["actor_json"] else None
    return EventEnvelopeJson(
        event_id=event_id,
        event_type=str(row["event_type"]),
        occurred_at=occurred_at,
        correlation_id=_optional_uuid(row["correlation_id"]),
        causation_id=_optional_uuid(row["causation_id"]),
        actor=actor or None,
        payload=_json_object(row["payload_json"]),
    )


def _find_broadcast_event_in_conn(
    conn: Any, variant_id: str, *, fallback_at: datetime
) -> EventEnvelopeJson | None:
    marks = ",".join("?" for _ in _BROADCAST_EVENT_TYPES)
    try:
        row = conn.execute(
            f"""
            SELECT event_id, event_type, occurred_at, correlation_id, causation_id,
                   actor_json, payload_json
            FROM events
            WHERE event_type IN ({marks})
              AND json_extract(payload_json, '$.variant_id') = ?
            ORDER BY occurred_at ASC, rowid ASC
            LIMIT 1
            """,
            (*_BROADCAST_EVENT_TYPES, str(variant_id)),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    return _event_from_row(row, fallback_at=fallback_at)


def _find_broadcast_event(
    variant_id: str, *, fallback_at: datetime
) -> EventEnvelopeJson | None:
    try:
        conn = get_connection()
    except sqlite3.OperationalError:
        return None
    return _find_broadcast_event_in_conn(conn, variant_id, fallback_at=fallback_at)


def _append_event(
    event_store: SqliteEventStore,
    *,
    event_id: UUID,
    event_type: str,
    occurred_at: datetime,
    correlation_id: UUID,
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


def _reaction_already_recorded(corr: UUID, reaction_marker: UUID) -> bool:
    """A reaction is done when its marker exists or bots already emitted events."""
    try:
        conn = get_connection()
        if conn.execute(
            "SELECT 1 FROM events WHERE event_id = ?", (str(reaction_marker),)
        ).fetchone() is not None:
            return True
        marks = ",".join("?" for _ in _REACTION_EVENT_TYPES)
        row = conn.execute(
            f"SELECT 1 FROM events WHERE correlation_id = ? "
            f"AND event_type IN ({marks}) LIMIT 1",
            (str(corr), *_REACTION_EVENT_TYPES),
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None


def _marker_ids(marker: Mapping[str, Any]) -> tuple[str, str]:
    card_id = marker.get("card_id")
    variant_id = marker.get("variant_id")
    if not isinstance(card_id, str) or not card_id.strip():
        raise ValueError("publication marker has no card_id")
    if not isinstance(variant_id, str) or not variant_id.strip():
        raise ValueError("publication marker has no variant_id")
    return card_id, variant_id


def _marker_matches_projection(
    marker: Mapping[str, Any], projection: Mapping[str, str]
) -> bool:
    return all(str(marker.get(field) or "") == projection[field] for field in _PUBLIC_FIELDS)


def _publish_one(
    projection: Mapping[str, str],
    *,
    as_of: datetime,
    news_service: NewsService,
    event_store: SqliteEventStore,
    reactor: Reactor | None,
    actor_id: str,
) -> CompanyDisclosurePublication:
    disclosure_id = projection["disclosure_id"]
    symbol = projection["symbol"]
    state = projection["state"]
    corr = publication_correlation_id(disclosure_id)
    marker_id = publication_event_id(disclosure_id)
    reaction_id = reaction_event_id(disclosure_id)
    new_events: list[EventEnvelopeJson] = []

    try:
        marker = _load_marker(marker_id, disclosure_id=disclosure_id)
        if marker is None:
            public_payload = _public_truth_payload(projection)
            with _atomic_company_news() as conn:
                # Serialize concurrent publishers before re-checking the marker.
                companies.acquire_company_write_lock(conn, symbol)
                marker = _load_marker_from_conn(
                    conn, marker_id, disclosure_id=disclosure_id
                )
                if marker is None:
                    card_id, card_event = news_service.create_card(
                        kind=COMPANY_DISCLOSURE_KIND,
                        image_anchor_id=None,
                        image_uri=None,
                        truth_payload=public_payload,
                        symbols=[symbol],
                        tags=[COMPANY_DISCLOSURE_TAG, disclosure_tag(disclosure_id)],
                        actor_id=actor_id,
                        correlation_id=corr,
                        now=as_of,
                    )
                    variant_id, variant_event = news_service.emit_variant(
                        card_id=card_id,
                        author_id=actor_id,
                        text=public_text_for_disclosure(projection),
                        correlation_id=corr,
                        now=as_of,
                        issuance={
                            "issuer_kind": "COMPANY",
                            "source_type": "company_disclosure",
                            "source_ref": disclosure_id,
                            "issued_at": as_of.isoformat(),
                            "scope": {
                                "symbol": symbol,
                                "state": state,
                                "disclosed_at": projection.get("disclosed_at"),
                            },
                            "attributes": {"disclosure_id": disclosure_id},
                        },
                    )
                    marker = {
                        **{field: projection[field] for field in _PUBLIC_FIELDS},
                        "card_id": card_id,
                        "variant_id": variant_id,
                    }
                    _append_event(
                        event_store,
                        event_id=marker_id,
                        event_type=COMPANY_DISCLOSURE_EMITTED_EVENT,
                        occurred_at=as_of,
                        correlation_id=corr,
                        actor_id=actor_id,
                        payload=marker,
                    )
                    new_events.extend([card_event, variant_event])
        if not _marker_matches_projection(marker, projection):
            raise ValueError("publication marker conflicts with the approved disclosure")
        card_id, variant_id = _marker_ids(marker)
    except Exception as exc:  # pragma: no cover - defensive path
        _log.exception("Failed to create public version for disclosure %s", disclosure_id)
        return CompanyDisclosurePublication(
            disclosure_id=disclosure_id,
            symbol=symbol,
            state=state,
            status=STATUS_FAILED,
            error=str(exc),
        )

    broadcast_event = _find_broadcast_event(variant_id, fallback_at=as_of)
    try:
        if broadcast_event is None:
            with _atomic_company_news() as conn:
                companies.acquire_company_write_lock(conn, symbol)
                broadcast_event = _find_broadcast_event_in_conn(
                    conn, variant_id, fallback_at=as_of
                )
                if broadcast_event is None:
                    _delivered, broadcast_event = news_service.broadcast_variant(
                        variant_id=variant_id,
                        channel=COMPANY_DISCLOSURE_CHANNEL,
                        visibility_level="NORMAL",
                        actor_id=actor_id,
                        limit_users=5000,
                        correlation_id=corr,
                        now=as_of,
                    )
                    new_events.append(broadcast_event)
    except Exception as exc:
        _log.exception("Failed to broadcast disclosure %s", disclosure_id)
        return CompanyDisclosurePublication(
            disclosure_id=disclosure_id,
            symbol=symbol,
            state=state,
            status=STATUS_BROADCAST_FAILED,
            card_id=card_id,
            variant_id=variant_id,
            public_payload=dict(projection),
            broadcast_event=None,
            events=tuple(new_events),
            error=str(exc),
        )

    reacted_now = False
    reaction_error: str | None = None
    if reactor is not None and not _reaction_already_recorded(corr, reaction_id):
        try:
            reaction_events = list(reactor(broadcast_event) or [])
            _append_event(
                event_store,
                event_id=reaction_id,
                event_type=COMPANY_DISCLOSURE_REACTED_EVENT,
                occurred_at=as_of,
                correlation_id=corr,
                actor_id=actor_id,
                payload={
                    "disclosure_id": disclosure_id,
                    "card_id": card_id,
                    "variant_id": variant_id,
                    "emitted": len(reaction_events),
                },
            )
            reacted_now = True
            new_events.extend(reaction_events)
        except Exception as exc:
            _log.exception("Failed to react to disclosure %s", disclosure_id)
            reaction_error = str(exc)

    if reaction_error is not None:
        status = STATUS_REACTION_FAILED
    elif new_events or reacted_now:
        status = STATUS_PUBLISHED
    else:
        status = STATUS_ALREADY_PUBLISHED
    return CompanyDisclosurePublication(
        disclosure_id=disclosure_id,
        symbol=symbol,
        state=state,
        status=status,
        card_id=card_id,
        variant_id=variant_id,
        public_payload=dict(projection),
        broadcast_event=broadcast_event,
        events=tuple(new_events),
        reacted=reacted_now,
        error=reaction_error,
    )


def publish_ready_company_disclosures(
    *,
    now: datetime | str | None = None,
    news_service: NewsService | None = None,
    event_store: SqliteEventStore | None = None,
    reactor: Reactor | None = None,
    actor_id: str = COMPANY_DISCLOSURE_ACTOR,
) -> list[CompanyDisclosurePublication]:
    """Publish every approved disclosure whose public entitlement time has come.

    ``now`` is the caller's logical clock snapshot.  The adapter re-checks that
    both ``disclosed_at`` and ``occurred_at`` are not in the future, so a
    paused or slow room clock can never publish early.

    ``reactor`` is an optional callback invoked at most once per disclosure
    after its public version is successfully broadcast.  Production passes
    :meth:`NewsTickEngine._commonbot_emergency_runner.maybe_react`; the
    callback is expected to persist its own emitted events and return them for
    the caller to fan out.  It is not consulted before the broadcast succeeds.

    Passing the same ``disclosure_id`` again (after a crash, restart, broadcast
    failure or a repeated tick) reuses the recorded version and never creates a
    second public card, variant, broadcast or bot reaction.
    """
    as_of = economic_now() if now is None else parse_time_utc(now, name="now")
    if event_store is None:
        event_store = SqliteEventStore()
    if news_service is None:
        news_service = NewsService(event_store)

    try:
        ready = company_facts.list_publication_ready_disclosures(as_of=as_of)
    except sqlite3.OperationalError:
        # Rooms that have not initialized the company schema have nothing to publish.
        return []

    outcomes: list[CompanyDisclosurePublication] = []
    for disclosure in ready:
        try:
            projection = _public_projection(disclosure)
        except (TypeError, ValueError) as exc:
            _log.warning("Skipping malformed company disclosure: %s", exc)
            outcomes.append(
                CompanyDisclosurePublication(
                    disclosure_id=str(disclosure.get("disclosure_id") or "")
                    if isinstance(disclosure, Mapping)
                    else "",
                    symbol=str(disclosure.get("symbol") or "")
                    if isinstance(disclosure, Mapping)
                    else "",
                    state=str(disclosure.get("state") or "")
                    if isinstance(disclosure, Mapping)
                    else "",
                    status=STATUS_INVALID,
                    error=str(exc),
                )
            )
            continue
        try:
            if not _is_due(projection, as_of):
                continue
        except ValueError as exc:
            _log.warning("Skipping company disclosure with invalid time: %s", exc)
            outcomes.append(
                CompanyDisclosurePublication(
                    disclosure_id=projection["disclosure_id"],
                    symbol=projection["symbol"],
                    state=projection["state"],
                    status=STATUS_INVALID,
                    error=str(exc),
                )
            )
            continue
        outcomes.append(
            _publish_one(
                projection,
                as_of=as_of,
                news_service=news_service,
                event_store=event_store,
                reactor=reactor,
                actor_id=actor_id,
            )
        )
    return outcomes
