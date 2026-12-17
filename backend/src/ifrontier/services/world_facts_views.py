"""Point-in-time and audience-scoped world-fact views and queries.

Internal/host readers see the latest recorded version by ``as_of`` including
candidates (flagged ``as_candidate=True``); public/player readers only see
approved reports whose ``disclosed_at`` is not later than ``as_of``.  Earlier
cut-offs keep seeing the reports that were public then, even after a later
correction/retraction is recorded or published.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from ifrontier.infra.sqlite import world_facts as wf_db
from ifrontier.services.world_facts import (
    AUDIENCE_INTERNAL,
    AUDIENCE_PLAYER,
    AUDIENCE_PUBLIC,
    RELATION_CONTRADICTS,
    RELATION_CORRECTS,
    RELATION_REPORTS,
    RELATION_RETRACTS,
    STATUS_ABSENT,
    STATUS_CANDIDATE,
    STATUS_PUBLISHED,
    STATUS_RETRACTED,
    STATUS_UNDISCLOSED,
    _AUTHORITATIVE_RELATIONS,
    _ensure_schema,
    _normalize_audience,
    _normalize_fact_key,
    _optional_time,
    _parse_stored,
    _record_content,
    public_fact_id,
)


def _public_projection(
    publication: Mapping[str, Any],
    record: Mapping[str, Any] | None,
    *,
    internal: bool = False,
) -> dict[str, Any]:
    status = STATUS_RETRACTED if publication["relation"] == RELATION_RETRACTS else STATUS_PUBLISHED
    projection: dict[str, Any] = {
        "public_fact_id": publication["public_fact_id"],
        "publication_status": publication["relation"],
        "status": status,
        "relation": publication["relation"],
        "version": int(publication["fact_version"]),
        "disclosed_at": publication["disclosed_at"],
        "occurred_at": (record or {}).get("occurred_at"),
        "summary": publication["summary"],
        "market_reference": wf_db.parse_json_object(publication["market_reference_json"]),
        "public_attributes": wf_db.parse_json_object(publication["public_attributes_json"]),
        "news_card_id": publication["news_card_id"],
        "news_variant_id": publication["news_variant_id"],
    }
    if record is not None:
        projection["kind"] = record["kind"]
        projection["subject"] = record["subject"]
        projection["scope"] = wf_db.parse_json_list(record["scope_json"])
    if internal:
        projection["publication_id"] = publication["publication_id"]
        projection["fact_record_id"] = publication["fact_record_id"]
        projection["recorded_at"] = publication["recorded_at"]
        projection["approved_by"] = publication["approved_by"]
    return projection


def _fact_publications_by_record(fact_key: str) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for publication in wf_db.list_fact_publications(fact_key):
        grouped.setdefault(str(publication["fact_record_id"]), []).append(publication)
    return grouped


def _internal_view(
    fact_key: str,
    *,
    as_of: datetime | None = None,
) -> dict[str, Any] | None:
    records = wf_db.list_fact_records(fact_key)
    if not records:
        return None
    visible: list[dict[str, Any]] = []
    for row in records:
        recorded = _parse_stored(row["recorded_at"])
        if as_of is not None and (recorded is None or recorded > as_of):
            continue
        visible.append(row)
    if not visible:
        return None
    record = visible[-1]
    publications = wf_db.list_fact_publications(fact_key)
    visible_pubs: list[dict[str, Any]] = []
    for publication in publications:
        disclosed = _parse_stored(publication["disclosed_at"])
        if as_of is not None and (disclosed is None or disclosed > as_of):
            continue
        visible_pubs.append(publication)

    record_pubs = [p for p in visible_pubs if p["fact_record_id"] == record["record_id"]]
    effective_pub: dict[str, Any] | None = None
    if record["status"] == "OCCURRED":
        for publication in record_pubs:
            if publication["relation"] in {
                RELATION_REPORTS,
                RELATION_CORRECTS,
                RELATION_CONTRADICTS,
            }:
                effective_pub = publication
    elif record["status"] == "RETRACTED":
        for publication in record_pubs:
            if publication["relation"] == RELATION_RETRACTS:
                effective_pub = publication

    if record["status"] == "CANDIDATE":
        status = STATUS_CANDIDATE
    elif record["status"] == "RETRACTED":
        status = STATUS_RETRACTED
    elif effective_pub is not None:
        status = STATUS_PUBLISHED
    else:
        status = STATUS_UNDISCLOSED

    happened = status in {STATUS_UNDISCLOSED, STATUS_PUBLISHED}
    supersedes = record["supersedes_record_id"]
    supersedes_version = None
    if supersedes:
        for prior in records:
            if prior["record_id"] == supersedes:
                supersedes_version = int(prior["version"])
                break

    view = _record_content(record)
    view.update(
        {
            "fact_key": fact_key,
            "status": status,
            "happened": happened,
            "as_candidate": status == STATUS_CANDIDATE,
            "visibility": "PUBLIC" if effective_pub is not None else "INTERNAL",
            "published_version": int(effective_pub["fact_version"]) if effective_pub else None,
            "disclosed_at": effective_pub["disclosed_at"] if effective_pub else None,
            "publication_relation": effective_pub["relation"] if effective_pub else None,
            "news_card_id": effective_pub["news_card_id"] if effective_pub else None,
            "news_variant_id": effective_pub["news_variant_id"] if effective_pub else None,
            "public_fact_id": public_fact_id(fact_key),
            "summary": effective_pub["summary"] if effective_pub else None,
            "market_reference": (
                wf_db.parse_json_object(effective_pub["market_reference_json"])
                if effective_pub
                else None
            ),
            "supersedes_version": supersedes_version,
            "correction_of_record_id": (
                supersedes if record["relation"] == "CORRECTION" else None
            ),
            "publications": [
                _public_projection(
                    publication,
                    next(
                        (
                            prior
                            for prior in records
                            if prior["record_id"] == publication["fact_record_id"]
                        ),
                        None,
                    ),
                    internal=True,
                )
                for publication in visible_pubs
            ],
        }
    )
    authoritative = [p for p in visible_pubs if p["relation"] in _AUTHORITATIVE_RELATIONS]
    latest_public = authoritative[-1] if authoritative else (visible_pubs[-1] if visible_pubs else None)
    if latest_public is not None:
        latest_record = next(
            (r for r in records if r["record_id"] == latest_public["fact_record_id"]), None
        )
        view["public_report"] = _public_projection(
            latest_public, latest_record, internal=True
        )
    else:
        view["public_report"] = None
    return view


def _public_view(
    fact_key: str,
    *,
    as_of: datetime | None = None,
) -> dict[str, Any] | None:
    publications = wf_db.list_fact_publications(fact_key)
    visible: list[dict[str, Any]] = []
    for publication in publications:
        disclosed = _parse_stored(publication["disclosed_at"])
        if as_of is not None and (disclosed is None or disclosed > as_of):
            continue
        visible.append(publication)
    if not visible:
        return None
    authoritative = [p for p in visible if p["relation"] in _AUTHORITATIVE_RELATIONS]
    effective = authoritative[-1] if authoritative else visible[-1]
    record = wf_db.get_fact_record(effective["fact_record_id"])
    if record is None:
        return None
    status = (
        STATUS_RETRACTED
        if effective["relation"] == RELATION_RETRACTS
        else STATUS_PUBLISHED
    )
    projections: list[dict[str, Any]] = []
    for publication in visible:
        record_for_pub = wf_db.get_fact_record(publication["fact_record_id"])
        projections.append(_public_projection(publication, record_for_pub, internal=False))
    content = _record_content(record)
    return {
        "fact_key": fact_key,
        "public_fact_id": effective["public_fact_id"],
        "status": status,
        "happened": status == STATUS_PUBLISHED,
        "as_candidate": False,
        "kind": content["kind"],
        "subject": content["subject"],
        "scope": content["scope"],
        "occurred_at": content["occurred_at"],
        "disclosed_at": effective["disclosed_at"],
        "relation": effective["relation"],
        "version": int(effective["fact_version"]),
        "summary": effective["summary"],
        "market_reference": wf_db.parse_json_object(effective["market_reference_json"]),
        "public_attributes": wf_db.parse_json_object(
            effective["public_attributes_json"]
        ),
        "news_card_id": effective["news_card_id"],
        "news_variant_id": effective["news_variant_id"],
        "visibility": "PUBLIC",
        "contested": any(p["relation"] == RELATION_CONTRADICTS for p in visible),
        "publications": projections,
    }


def get_fact(
    fact_key: str,
    *,
    audience: str = AUDIENCE_PUBLIC,
    observer: str | None = None,
    as_of: datetime | str | None = None,
) -> dict[str, Any] | None:
    """Read one fact for an audience and logical cut-off.

    Public/player readers only ever see approved reports whose ``disclosed_at``
    is not later than ``as_of``; a candidate or an undisclosed occurrence
    returns ``None``.  Internal/host readers see the latest version recorded by
    ``as_of`` including candidates (flagged ``as_candidate=True``).
    """
    view = _normalize_audience(audience, observer)
    key = _normalize_fact_key(fact_key)
    cutoff = _optional_time(as_of, name="as_of")
    _ensure_schema()
    if view == "public":
        return _public_view(key, as_of=cutoff)
    return _internal_view(key, as_of=cutoff)


def get_fact_state(
    fact_key: str,
    *,
    as_of: datetime | str | None = None,
    audience: str = AUDIENCE_INTERNAL,
    observer: str | None = None,
) -> str:
    """Effective state: ``ABSENT|CANDIDATE|UNDISCLOSED|PUBLISHED|RETRACTED``.

    For a public/player caller the result is limited to ``PUBLISHED``,
    ``RETRACTED`` or ``ABSENT``.  A candidate is never reported as occurred.
    """
    view = _normalize_audience(audience, observer)
    key = _normalize_fact_key(fact_key)
    cutoff = _optional_time(as_of, name="as_of")
    _ensure_schema()
    fact = _public_view(key, as_of=cutoff) if view == "public" else _internal_view(key, as_of=cutoff)
    return str(fact["status"]) if fact is not None else STATUS_ABSENT


def _matches_filters(
    fact: Mapping[str, Any],
    *,
    kind: str | None,
    subject: str | None,
    scope: str | None,
    status: str | None,
) -> bool:
    if kind is not None and str(fact.get("kind") or "") != str(kind):
        return False
    if subject is not None and str(fact.get("subject") or "") != str(subject):
        return False
    if scope is not None:
        scope_list = list(fact.get("scope") or [])
        if str(scope) not in scope_list and str(fact.get("subject") or "") != str(scope):
            return False
    if status is not None:
        wanted = str(status).strip().upper()
        current = str(fact.get("status") or "").upper()
        if wanted == "OCCURRED":
            if current not in {STATUS_UNDISCLOSED, STATUS_PUBLISHED}:
                return False
        elif wanted != current:
            return False
    return True


def list_visible_facts(
    *,
    audience: str = AUDIENCE_PUBLIC,
    observer: str | None = None,
    as_of: datetime | str | None = None,
    kind: str | None = None,
    subject: str | None = None,
    scope: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """List every fact visible to ``audience`` at ``as_of``.

    Public/player queries only return publicly reported facts; candidates and
    undisclosed occurrences are absent.  Internal/host queries require a
    trusted caller and also include candidates.
    """
    view = _normalize_audience(audience, observer)
    cutoff = _optional_time(as_of, name="as_of")
    _ensure_schema()
    results: list[dict[str, Any]] = []
    if view == "public":
        seen: set[str] = set()
        for publication in wf_db.list_all_fact_publications():
            key = str(publication["fact_key"])
            if key in seen:
                continue
            seen.add(key)
            fact = _public_view(key, as_of=cutoff)
            if fact is not None and _matches_filters(
                fact, kind=kind, subject=subject, scope=scope, status=status
            ):
                results.append(fact)
        results.sort(key=lambda f: (str(f.get("disclosed_at") or ""), str(f.get("fact_key") or "")))
        return results
    for row in wf_db.list_latest_fact_records():
        key = str(row["fact_key"])
        fact = _internal_view(key, as_of=cutoff)
        if fact is not None and _matches_filters(
            fact, kind=kind, subject=subject, scope=scope, status=status
        ):
            results.append(fact)
    results.sort(key=lambda f: (str(f.get("fact_key") or ""),))
    return results


def list_public_reports(
    fact_key: str, *, as_of: datetime | str | None = None
) -> list[dict[str, Any]]:
    """Approved public projections for one fact, ordered by disclosure time."""
    key = _normalize_fact_key(fact_key)
    cutoff = _optional_time(as_of, name="as_of")
    _ensure_schema()
    projections: list[dict[str, Any]] = []
    for publication in wf_db.list_fact_publications(key):
        disclosed = _parse_stored(publication["disclosed_at"])
        if cutoff is not None and (disclosed is None or disclosed > cutoff):
            continue
        record = wf_db.get_fact_record(publication["fact_record_id"])
        projections.append(_public_projection(publication, record, internal=False))
    return projections


def list_fact_history(
    fact_key: str,
    *,
    audience: str = AUDIENCE_INTERNAL,
    observer: str | None = None,
) -> list[dict[str, Any]]:
    """Append-only history of one fact identity.

    Internal/host callers get every version with its relation and attached
    publications.  Public/player callers only get the public report list; they
    never see candidate or undisclosed versions.
    """
    view = _normalize_audience(audience, observer)
    key = _normalize_fact_key(fact_key)
    _ensure_schema()
    if view == "public":
        return list_public_reports(key)
    records = wf_db.list_fact_records(key)
    grouped = _fact_publications_by_record(key)
    history: list[dict[str, Any]] = []
    for record in records:
        content = _record_content(record)
        content["version"] = int(record["version"])
        content["record_status"] = record["status"]
        content["publications"] = [
            _public_projection(
                publication,
                record,
                internal=True,
            )
            for publication in grouped.get(str(record["record_id"]), [])
        ]
        history.append(content)
    return history
