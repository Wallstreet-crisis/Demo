"""Approved public reports for world-fact versions.

A publication records the public entitlement time, the report-to-fact relation
(``REPORTS``/``CORRECTS``/``RETRACTS``/``CONTRADICTS``) and the concrete news
card/variant produced through the existing ``NewsService``.  Deterministic
publication IDs and progress markers in the existing event store make retries
and restarts create at most one card, variant, broadcast and bot reaction.  A
report may carry a read-only market reference; nothing here changes a trade
price or operating fact.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid5

from ifrontier.core.logger import get_logger
from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.infra.sqlite import world_facts as wf_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services.news import NewsService
from ifrontier.services.world_facts import (
    AUDIENCE_INTERNAL,
    PUBLICATION_RELATIONS,
    RELATION_CONTRADICTS,
    RELATION_CORRECTS,
    RELATION_REPORTS,
    RELATION_RETRACTS,
    WorldFactConflictError,
    WorldFactError,
    WorldFactNotFoundError,
    WorldFactStateError,
    WorldFactValidationError,
    _PROGRESS_NAMESPACE,
    _append_event,
    _atomic,
    _canonical,
    _ensure_schema,
    _event_payload,
    _iso,
    _lock_fact_write,
    _normalize_fact_key,
    _normalize_label,
    _normalize_mapping,
    _parse_stored,
    _require_aware,
    _resolve_now,
    public_fact_id,
)
from ifrontier.services.world_market import (
    _normalize_market_reference,
    build_market_reference,
    describe_market_reference,
)

_log = get_logger(__name__)

WORLD_FACT_PUBLISHED_EVENT = "world.fact.published"
WORLD_FACT_REACTED_EVENT = "world.fact.reacted"
_BROADCAST_EVENT_TYPES = ("news.broadcasted", "EventType.NEWS_BROADCASTED")
_REACTION_EVENT_TYPES = (
    "ai.commonbot.decision",
    "EventType.AI_COMMONBOT_DECISION",
    "trade.intent_submitted",
    "EventType.TRADE_INTENT_SUBMITTED",
)
_PUBLICATION_STATUS_PUBLISHED = "PUBLISHED"
_PUBLICATION_STATUS_ALREADY = "ALREADY_PUBLISHED"
_PUBLICATION_STATUS_BROADCAST_FAILED = "BROADCAST_FAILED"
_PUBLICATION_STATUS_REACTION_FAILED = "REACTION_FAILED"
_PUBLICATION_STATUS_FAILED = "FAILED"


@dataclass(frozen=True)
class PublicationResult:
    """Outcome of an idempotent public-report publication."""

    publication_id: str
    public_fact_id: str
    fact_key: str
    version: int
    relation: str
    status: str
    disclosed_at: str
    card_id: str | None = None
    variant_id: str | None = None
    summary: str | None = None
    market_reference: dict[str, Any] | None = None
    idempotent: bool = False
    events: tuple[EventEnvelopeJson, ...] = ()
    error: str | None = None


def _publication_id(record_id: str, relation: str) -> str:
    return f"wfpubr:{uuid5(_PROGRESS_NAMESPACE, f'publication:{record_id}:{relation}')}"


def _publication_marker_id(publication_id: str) -> UUID:
    return uuid5(_PROGRESS_NAMESPACE, f"published:{publication_id}")


def _publication_reaction_marker_id(publication_id: str) -> UUID:
    return uuid5(_PROGRESS_NAMESPACE, f"reacted:{publication_id}")


def _publication_correlation_id(publication_id: str) -> UUID:
    return uuid5(_PROGRESS_NAMESPACE, f"correlation:{publication_id}")


def _event_from_row(row: Any, *, fallback_at: datetime) -> EventEnvelopeJson | None:
    try:
        event_id = UUID(str(row["event_id"]))
    except (TypeError, ValueError):
        return None
    try:
        occurred_at = _require_aware(row["occurred_at"], name="occurred_at")
    except WorldFactValidationError:
        occurred_at = fallback_at
    try:
        correlation_id = (
            UUID(str(row["correlation_id"])) if row["correlation_id"] else None
        )
    except (TypeError, ValueError):
        correlation_id = None
    actor = _event_payload(row["actor_json"]) if "actor_json" in row.keys() and row["actor_json"] else None
    return EventEnvelopeJson(
        event_id=event_id,
        event_type=str(row["event_type"]),
        occurred_at=occurred_at,
        correlation_id=correlation_id,
        causation_id=None,
        actor=actor or None,
        payload=_event_payload(row["payload_json"]),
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


def _find_broadcast_event(variant_id: str, *, fallback_at: datetime) -> EventEnvelopeJson | None:
    try:
        conn = get_connection()
    except sqlite3.OperationalError:
        return None
    return _find_broadcast_event_in_conn(conn, variant_id, fallback_at=fallback_at)


def _load_marker_from_conn(
    conn: Any, event_id: UUID, *, publication_id: str
) -> dict[str, Any] | None:
    try:
        row = conn.execute(
            "SELECT payload_json FROM events WHERE event_id = ?", (str(event_id),)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    payload = _event_payload(row["payload_json"])
    if str(payload.get("publication_id") or "") != publication_id:
        raise WorldFactConflictError("publication marker belongs to another publication")
    return payload


def _reaction_already_recorded(corr: UUID | None, marker_id: UUID) -> bool:
    if corr is None:
        return False
    try:
        conn = get_connection()
        if conn.execute(
            "SELECT 1 FROM events WHERE event_id = ?", (str(marker_id),)
        ).fetchone() is not None:
            return True
        marks = ",".join("?" for _ in _REACTION_EVENT_TYPES)
        row = conn.execute(
            f"SELECT 1 FROM events WHERE correlation_id = ? AND event_type IN ({marks}) LIMIT 1",
            (str(corr), *_REACTION_EVENT_TYPES),
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None


def _default_summary(record: Mapping[str, Any], relation: str) -> str:
    subject = str(record["subject"])
    kind = str(record["kind"])
    if relation == RELATION_RETRACTS:
        return f"Earlier report about {subject} ({kind}) is retracted"
    if relation == RELATION_CORRECTS:
        return f"Correction to earlier report about {subject} ({kind})"
    return f"{kind} involving {subject}"


def _public_payload(
    *,
    publication_id: str,
    public_id: str,
    record: Mapping[str, Any],
    relation: str,
    disclosed_iso: str,
    summary: str,
    market_reference: dict[str, Any] | None,
    public_attributes: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "kind": "WORLD_FACT",
        "publication_id": publication_id,
        "public_fact_id": public_id,
        "world_fact_kind": str(record["kind"]),
        "subject": str(record["subject"]),
        "scope": wf_db.parse_json_list(record["scope_json"]),
        "version": int(record["version"]),
        "occurred_at": record["occurred_at"],
        "disclosed_at": disclosed_iso,
        "relation": relation,
        "summary": summary,
        "market_reference": market_reference,
        "public_attributes": public_attributes or {},
        "as_candidate": False,
    }


def public_text_for_report(report: Mapping[str, Any]) -> str:
    """Render the public news text using only public/report fields."""
    relation = str(report.get("relation") or RELATION_REPORTS)
    prefix = {
        RELATION_RETRACTS: "Retraction report",
        RELATION_CORRECTS: "Correction report",
        RELATION_CONTRADICTS: "Contested report",
    }.get(relation, "World event report")
    subject = str(report.get("subject") or "")
    scope = list(report.get("scope") or [])
    occurred_at = report.get("occurred_at")
    disclosed_at = report.get("disclosed_at")
    summary = str(report.get("summary") or "")
    text = (
        f"{prefix} ({relation}) {report.get('public_fact_id')}: {summary}. "
        f"Subject: {subject}; occurred_at: {occurred_at}; disclosed_at: {disclosed_at}."
    )
    if scope:
        text += f" Scope: {', '.join(str(s) for s in scope)}."
    market_text = describe_market_reference(report.get("market_reference"))
    if market_text:
        text += f" {market_text}"
    return text


def _symbols_for_report(
    record: Mapping[str, Any],
    *,
    symbols: Sequence[str] | None,
    market_reference: Mapping[str, Any] | None,
) -> list[str]:
    result: list[str] = []
    if symbols:
        for symbol in symbols:
            if isinstance(symbol, str) and symbol.strip() and symbol.strip().upper() not in result:
                result.append(symbol.strip().upper())
    candidates = list(wf_db.parse_json_list(record["scope_json"])) + [str(record["subject"])]
    for item in candidates:
        if isinstance(item, str) and item.startswith("company:"):
            symbol = item.split(":", 1)[1].strip().upper()
            if symbol and symbol not in result:
                result.append(symbol)
    if isinstance(market_reference, Mapping):
        symbol = str(market_reference.get("symbol") or "").strip().upper()
        if symbol and symbol not in result:
            result.append(symbol)
    return result


def _verify_publication_semantics(
    publication: Mapping[str, Any],
    *,
    fact_record_id: str,
    relation: str,
    disclosed_iso: str,
    summary: str,
    market_reference_json: str,
    public_attributes_json: str,
) -> None:
    if (
        str(publication["fact_record_id"]) != fact_record_id
        or str(publication["relation"]) != relation
        or str(publication["disclosed_at"]) != disclosed_iso
        or str(publication["summary"]) != summary
        or str(publication["market_reference_json"]) != market_reference_json
        or str(publication["public_attributes_json"]) != public_attributes_json
    ):
        raise WorldFactConflictError(
            "the same fact/version/relation was already published with different semantics"
        )


def publish_fact(
    fact_key: str,
    *,
    relation: str | None = None,
    disclosed_at: datetime | str | None = None,
    now: datetime | str | None = None,
    summary: str | None = None,
    market_symbol: str | None = None,
    market_reference: Mapping[str, Any] | None = None,
    approved_by: str = "host:world-facts",
    kind: str = "WORLD_EVENT",
    symbols: Sequence[str] | None = None,
    tags: Sequence[str] | None = None,
    public_attributes: Mapping[str, Any] | None = None,
    news_service: NewsService | None = None,
    event_store: SqliteEventStore | None = None,
    reactor: Callable[[EventEnvelopeJson], Any] | None = None,
    actor_id: str = "system",
    version: int | None = None,
) -> PublicationResult:
    """Publish an approved public report for the latest occurred/retracted version.

    Idempotent by ``(fact_record_id, relation)``.  A candidate cannot be
    published as an occurred report; a correction/retraction must be published
    explicitly (``relation`` defaults to ``REPORTS`` / ``CORRECTS`` /
    ``RETRACTS`` based on the version).  Repeating the call or retrying after a
    broadcast failure reuses the same card/variant and never duplicates the
    news row, broadcast or bot reaction.
    """
    key = _normalize_fact_key(fact_key)
    now_dt = _resolve_now(now)
    disclosed_dt = now_dt if disclosed_at is None else _require_aware(disclosed_at, name="disclosed_at")
    disclosed_iso = _iso(disclosed_dt)
    now_iso = _iso(now_dt)
    if disclosed_dt > now_dt:
        raise WorldFactValidationError(
            "disclosed_at cannot be later than now; call publish_fact when the disclosure is due"
        )
    approved = _normalize_label(approved_by, name="approved_by")
    kind_s = _normalize_label(kind, name="kind")
    _ensure_schema()

    target = (
        wf_db.get_fact_record_by_version(key, int(version))
        if version is not None
        else wf_db.get_latest_fact_record(key)
    )
    if target is None:
        raise WorldFactNotFoundError("unknown world fact")
    latest = wf_db.get_latest_fact_record(key)
    if latest is None or int(latest["version"]) != int(target["version"]):
        raise WorldFactConflictError("only the latest fact version can be published")
    if target["status"] == "CANDIDATE":
        raise WorldFactStateError(
            "a candidate fact that has not occurred cannot be published as an occurred event"
        )
    rel = (
        str(relation).strip().upper()
        if relation is not None
        else (
            RELATION_RETRACTS
            if target["status"] == "RETRACTED"
            else (RELATION_CORRECTS if target["relation"] == "CORRECTION" else RELATION_REPORTS)
        )
    )
    if rel not in PUBLICATION_RELATIONS:
        raise WorldFactValidationError(
            "relation must be REPORTS, CORRECTS, RETRACTS or CONTRADICTS"
        )
    if target["status"] == "RETRACTED" and rel != RELATION_RETRACTS:
        raise WorldFactStateError("a retracted fact can only be published with relation RETRACTS")
    if target["status"] == "OCCURRED" and rel == RELATION_RETRACTS:
        raise WorldFactStateError("retract the fact before publishing a retraction report")
    if target["status"] == "OCCURRED":
        occurred_dt = _parse_stored(target["occurred_at"])
        if occurred_dt is not None and disclosed_dt < occurred_dt:
            raise WorldFactValidationError("disclosed_at cannot precede the fact's occurred_at")
    if target["status"] == "RETRACTED":
        retracted_dt = _parse_stored(target["recorded_at"])
        if retracted_dt is not None and disclosed_dt < retracted_dt:
            raise WorldFactValidationError("disclosed_at cannot precede the fact's retraction time")

    public_attrs = _normalize_mapping(public_attributes, name="public_attributes")
    public_attrs_json = _canonical(public_attrs, name="public_attributes")
    market_ref: dict[str, Any] | None
    if market_reference is not None:
        market_ref = _normalize_market_reference(market_reference)
    elif market_symbol is not None:
        market_ref = build_market_reference(market_symbol, as_of=now_dt)
    else:
        market_ref = None
    market_json = _canonical(market_ref, name="market_reference") if market_ref else "{}"
    summary_s = (
        summary.strip()
        if isinstance(summary, str) and summary.strip()
        else _default_summary(target, rel)
    )
    public_id = public_fact_id(key)
    pub_id = _publication_id(str(target["record_id"]), rel)
    marker_id = _publication_marker_id(pub_id)
    reaction_marker = _publication_reaction_marker_id(pub_id)
    corr = _publication_correlation_id(pub_id)
    payload = _public_payload(
        publication_id=pub_id,
        public_id=public_id,
        record=target,
        relation=rel,
        disclosed_iso=disclosed_iso,
        summary=summary_s,
        market_reference=market_ref,
        public_attributes=public_attrs,
    )
    text = public_text_for_report(
        {
            **payload,
            "occurred_at": target["occurred_at"],
        }
    )
    symbol_list = _symbols_for_report(target, symbols=symbols, market_reference=market_ref)
    tag_list: list[str] = ["world_fact", f"world_fact:{rel.lower()}"]
    if tags:
        for tag in tags:
            if isinstance(tag, str) and tag.strip() and tag.strip() not in tag_list:
                tag_list.append(tag.strip())
    if news_service is None:
        news_service = NewsService(event_store or SqliteEventStore())
    if event_store is None:
        event_store = SqliteEventStore()

    created_now = False
    new_events: list[EventEnvelopeJson] = []
    try:
        with _atomic() as conn:
            _lock_fact_write(conn, key)
            existing = wf_db.get_fact_publication_for(str(target["record_id"]), rel)
            marker = _load_marker_from_conn(conn, marker_id, publication_id=pub_id)
            if existing is not None:
                _verify_publication_semantics(
                    existing,
                    fact_record_id=str(target["record_id"]),
                    relation=rel,
                    disclosed_iso=disclosed_iso,
                    summary=summary_s,
                    market_reference_json=market_json,
                    public_attributes_json=public_attrs_json,
                )
                card_id = existing["news_card_id"] or (marker or {}).get("card_id")
                variant_id = existing["news_variant_id"] or (marker or {}).get("variant_id")
                if not variant_id:
                    raise WorldFactError("existing publication has no news version")
            elif marker is not None:
                card_id = str(marker.get("card_id") or "")
                variant_id = str(marker.get("variant_id") or "")
                if not card_id or not variant_id:
                    raise WorldFactError("publication marker is incomplete")
                marker_market = marker.get("market_reference")
                marker_market_json = (
                    _canonical(marker_market, name="market_reference")
                    if marker_market
                    else "{}"
                )
                if (
                    str(marker.get("publication_id") or "") != pub_id
                    or str(marker.get("public_fact_id") or "") != public_id
                    or int(marker.get("version") or -1) != int(target["version"])
                    or str(marker.get("relation") or "") != rel
                    or str(marker.get("disclosed_at") or "") != disclosed_iso
                    or str(marker.get("summary") or "") != summary_s
                    or marker_market_json != market_json
                ):
                    raise WorldFactConflictError(
                        "publication progress marker conflicts with the requested report"
                    )
                wf_db.insert_fact_publication(
                    publication_id=pub_id,
                    public_fact_id=public_id,
                    fact_key=key,
                    fact_record_id=str(target["record_id"]),
                    fact_version=int(target["version"]),
                    relation=rel,
                    disclosed_at=disclosed_iso,
                    recorded_at=now_iso,
                    approved_by=approved,
                    news_card_id=card_id,
                    news_variant_id=variant_id,
                    summary=summary_s,
                    market_reference_json=market_json,
                    public_attributes_json=public_attrs_json,
                )
            else:
                card_id, card_event = news_service.create_card(
                    kind=kind_s,
                    image_anchor_id=None,
                    image_uri=None,
                    truth_payload=payload,
                    symbols=symbol_list,
                    tags=tag_list,
                    actor_id=actor_id,
                    correlation_id=corr,
                    now=now_dt,
                )
                variant_id, variant_event = news_service.emit_variant(
                    card_id=card_id,
                    author_id=actor_id,
                    text=text,
                    correlation_id=corr,
                    now=now_dt,
                    issuance={
                        "issuer_kind": "WORLD_FACT",
                        "source_type": "world_fact_publication",
                        "source_ref": public_id,
                        "issued_at": now_dt.isoformat(),
                        "scope": {
                            "relation": rel,
                            "symbols": list(symbol_list),
                            "fact_version": int(target.get("version") or 0),
                            "publication_kind": kind_s,
                        },
                        "attributes": {
                            "public_fact_id": public_id,
                            "relation": rel,
                        },
                    },
                )
                marker_payload = {
                    **payload,
                    "card_id": card_id,
                    "variant_id": variant_id,
                    "summary": summary_s,
                    "market_reference": market_ref,
                }
                marker_event = _append_event(
                    event_store,
                    event_id=marker_id,
                    event_type=WORLD_FACT_PUBLISHED_EVENT,
                    occurred_at=now_dt,
                    correlation_id=corr,
                    actor_id=actor_id,
                    payload=marker_payload,
                )
                wf_db.insert_fact_publication(
                    publication_id=pub_id,
                    public_fact_id=public_id,
                    fact_key=key,
                    fact_record_id=str(target["record_id"]),
                    fact_version=int(target["version"]),
                    relation=rel,
                    disclosed_at=disclosed_iso,
                    recorded_at=now_iso,
                    approved_by=approved,
                    news_card_id=card_id,
                    news_variant_id=variant_id,
                    summary=summary_s,
                    market_reference_json=market_json,
                    public_attributes_json=public_attrs_json,
                )
                new_events.extend([card_event, variant_event, marker_event])
                created_now = True
    except Exception as exc:
        _log.exception("Failed to publish world fact %s", key)
        return PublicationResult(
            publication_id=pub_id,
            public_fact_id=public_id,
            fact_key=key,
            version=int(target["version"]),
            relation=rel,
            status=_PUBLICATION_STATUS_FAILED,
            disclosed_at=disclosed_iso,
            summary=summary_s,
            market_reference=market_ref,
            idempotent=False,
            error=str(exc),
        )

    broadcast_event = _find_broadcast_event(variant_id, fallback_at=now_dt)
    if broadcast_event is None:
        try:
            with _atomic() as conn:
                _lock_fact_write(conn, key)
                broadcast_event = _find_broadcast_event_in_conn(
                    conn, variant_id, fallback_at=now_dt
                )
                if broadcast_event is None:
                    _delivered, broadcast_event = news_service.broadcast_variant(
                        variant_id=variant_id,
                        channel="GLOBAL_MANDATORY",
                        visibility_level="NORMAL",
                        actor_id=actor_id,
                        limit_users=5000,
                        correlation_id=corr,
                        now=now_dt,
                    )
                    new_events.append(broadcast_event)
        except Exception as exc:
            _log.exception("Failed to broadcast world fact report %s", pub_id)
            return PublicationResult(
                publication_id=pub_id,
                public_fact_id=public_id,
                fact_key=key,
                version=int(target["version"]),
                relation=rel,
                status=_PUBLICATION_STATUS_BROADCAST_FAILED,
                disclosed_at=disclosed_iso,
                card_id=card_id,
                variant_id=variant_id,
                summary=summary_s,
                market_reference=market_ref,
                idempotent=not created_now,
                events=tuple(new_events),
                error=str(exc),
            )

    reacted_now = False
    reaction_error: str | None = None
    if reactor is not None and not _reaction_already_recorded(corr, reaction_marker):
        try:
            reaction_events = list(reactor(broadcast_event) or [])
            _append_event(
                event_store,
                event_id=reaction_marker,
                event_type=WORLD_FACT_REACTED_EVENT,
                occurred_at=now_dt,
                correlation_id=corr,
                actor_id=actor_id,
                payload={
                    "publication_id": pub_id,
                    "public_fact_id": public_id,
                    "card_id": card_id,
                    "variant_id": variant_id,
                    "emitted": len(reaction_events),
                },
            )
            reacted_now = True
            new_events.extend(reaction_events)
        except Exception as exc:
            _log.exception("Failed to react to world fact report %s", pub_id)
            reaction_error = str(exc)

    if reaction_error is not None:
        status = _PUBLICATION_STATUS_REACTION_FAILED
    elif created_now or new_events or reacted_now:
        status = _PUBLICATION_STATUS_PUBLISHED
    else:
        status = _PUBLICATION_STATUS_ALREADY
    return PublicationResult(
        publication_id=pub_id,
        public_fact_id=public_id,
        fact_key=key,
        version=int(target["version"]),
        relation=rel,
        status=status,
        disclosed_at=disclosed_iso,
        card_id=card_id,
        variant_id=variant_id,
        summary=summary_s,
        market_reference=market_ref,
        idempotent=not created_now,
        events=tuple(new_events),
        error=reaction_error,
    )


# --- Read-side separation: occurrence vs approved report vs actual broadcast ---

_ANNOUNCED_RELATIONS = frozenset(
    {RELATION_REPORTS, RELATION_CORRECTS, RELATION_RETRACTS}
)


def _broadcast_rows(conn: Any, *, variant_id: str | None = None, card_id: str | None = None):
    marks = ",".join("?" for _ in _BROADCAST_EVENT_TYPES)
    try:
        rows = conn.execute(
            f"SELECT occurred_at, payload_json FROM events WHERE event_type IN ({marks}) "
            "ORDER BY rowid ASC",
            _BROADCAST_EVENT_TYPES,
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    result = []
    for row in rows:
        payload = _event_payload(row["payload_json"])
        if variant_id is not None and str(payload.get("variant_id") or "") != str(variant_id):
            continue
        if card_id is not None and str(payload.get("card_id") or "") != str(card_id):
            continue
        try:
            dt = _require_aware(row["occurred_at"], name="occurred_at")
        except WorldFactValidationError:
            dt = None
        if dt is not None:
            result.append((dt, payload))
    return result


def report_publication_state(
    fact_key: str,
    *,
    relation: str | None = None,
    as_of: datetime | str | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Read-only separation of "it happened", "a report was published" and
    "that exact report version actually aired".

    ``fact_state`` comes from the authoritative world-fact versions
    (``OCCURRED`` / ``UNDISCLOSED`` / ``PUBLISHED`` / ``RETRACTED``).  Each
    publication row names one exact news version; ``broadcasted`` is True only
    when a ``news.broadcasted`` event names *that* variant id at or before the
    cutoff.  Broadcasts of other variants of the same card (a reverse copy, a
    correction, a failure alternative) are reported separately under
    ``other_variant_broadcasts`` and never count as announcing this report.
    """
    key = _normalize_fact_key(fact_key)
    when = None
    if as_of is not None:
        when = _require_aware(as_of, name="as_of")
    elif now is not None:
        when = _require_aware(now, name="now")
    rel_filter = str(relation).strip().upper() if relation is not None else None
    if rel_filter is not None and rel_filter not in PUBLICATION_RELATIONS:
        raise WorldFactValidationError(
            "relation must be REPORTS, CORRECTS, RETRACTS or CONTRADICTS"
        )
    state = "ABSENT"
    internal: dict[str, Any] | None = None
    try:
        from ifrontier.services.world_facts_views import _internal_view, get_fact_state

        state = get_fact_state(key, as_of=when, audience=AUDIENCE_INTERNAL)
        internal = _internal_view(key, as_of=when)
    except Exception:
        state = "ABSENT"
        internal = None
    try:
        publications = wf_db.list_fact_publications(key)
    except Exception:
        publications = []
    conn = get_connection()
    items: list[dict[str, Any]] = []
    pending_items: list[dict[str, Any]] = []
    for publication in publications:
        rel = str(publication["relation"])
        if rel_filter is not None and rel != rel_filter:
            continue
        disclosed_dt = _parse_stored(publication["disclosed_at"])
        visible = disclosed_dt is not None and (when is None or disclosed_dt <= when)
        variant_id = str(publication["news_variant_id"] or "")
        card_id = str(publication["news_card_id"] or "")
        exact = [
            dt
            for dt, _payload in _broadcast_rows(conn, variant_id=variant_id)
            if when is None or dt <= when
        ] if variant_id else []
        others: list[dict[str, Any]] = []
        seen_others: set[str] = set()
        for dt, payload in _broadcast_rows(conn, card_id=card_id):
            other_variant = str(payload.get("variant_id") or "")
            if not other_variant or other_variant == variant_id:
                continue
            if when is not None and dt > when:
                continue
            if other_variant in seen_others:
                continue
            seen_others.add(other_variant)
            others.append(
                {"variant_id": other_variant, "broadcast_at": _iso(dt)}
            )
        broadcast_at = _iso(min(exact)) if exact else None
        item = {
                "publication_id": publication["publication_id"],
                "public_fact_id": publication["public_fact_id"],
                "relation": rel,
                "fact_version": int(publication["fact_version"]),
                "fact_record_id": publication["fact_record_id"],
                "disclosed_at": publication["disclosed_at"],
                "recorded_at": publication["recorded_at"],
                "approved_by": publication["approved_by"],
                "card_id": card_id or None,
                "variant_id": variant_id or None,
                "summary": publication["summary"],
                "visible_at_cutoff": visible,
                "broadcasted": broadcast_at is not None,
                "broadcast_at": broadcast_at,
                "broadcast_count": len(exact),
                "other_variant_broadcasts": others,
                "status": "ANNOUNCED" if broadcast_at is not None else "PUBLISHED_NOT_BROADCAST",
            }
        if visible:
            items.append(item)
        else:
            pending_items.append(
                {
                    **item,
                    "status": "NOT_YET_PUBLIC",
                    "broadcasted": False,
                    "broadcast_at": None,
                    "broadcast_count": 0,
                    "other_variant_broadcasts": [],
                }
            )
    announced = [
        item["publication_id"]
        for item in items
        if item["broadcasted"] and item["relation"] in _ANNOUNCED_RELATIONS
    ]
    return {
        "fact_key": key,
        "as_of": _iso(when) if when is not None else None,
        "fact_state": state,
        "fact_happened": state in {"UNDISCLOSED", "PUBLISHED"},
        "fact_retracted": state == "RETRACTED",
        "occurred_at": (internal or {}).get("occurred_at"),
        "current_version": (internal or {}).get("version"),
        "publications": items,
        "not_yet_public": pending_items,
        "announced_publication_ids": announced,
        "announced": bool(announced),
    }


def publication_report_broadcasted(
    fact_key: str,
    *,
    relation: str | None = None,
    as_of: datetime | str | None = None,
    now: datetime | str | None = None,
) -> bool:
    """True only when an approved report for this fact actually aired.

    The authoritative occurrence state, the existence of a publication row and
    an unrelated broadcast of another card version are each insufficient; this
    requires a broadcast event for the exact published variant.
    """
    state = report_publication_state(fact_key, relation=relation, as_of=as_of, now=now)
    return bool(state["announced"])
