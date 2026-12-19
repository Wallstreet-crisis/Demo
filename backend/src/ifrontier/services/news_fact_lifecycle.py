"""Public fact lifecycle: ended normally vs reported wrongly vs still active.

Split out of :mod:`news_lifecycle` (which re-exports these names).  Only
public fact reports are read; an undisclosed successor can never make an
observer's visible state look "ended".
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Mapping

from ifrontier.services.news_lifecycle import _iso, _parse_optional, resolve_now

_END_KEYS = ("ends_fact_key", "ends_fact_keys", "resolves_fact_key", "ends")
_UNTIL_KEYS = ("effective_until", "valid_until", "ends_at")


def _referenced_fact_keys(fact: Mapping[str, Any]) -> set[str]:
    attrs = fact.get("public_attributes") or {}
    refs: set[str] = set()
    if isinstance(attrs, Mapping):
        for key in _END_KEYS:
            raw = attrs.get(key)
            if isinstance(raw, str) and raw.strip():
                refs.add(raw.strip())
            elif isinstance(raw, (list, tuple, set)):
                refs.update(str(item).strip() for item in raw if str(item).strip())
    refs.discard(str(fact.get("fact_key") or ""))
    return refs


def _effective_until(fact: Mapping[str, Any]) -> datetime | None:
    attrs = fact.get("public_attributes") or {}
    if not isinstance(attrs, Mapping):
        return None
    for key in _UNTIL_KEYS:
        ts = _parse_optional(attrs.get(key))
        if ts is not None:
            return ts
    return None


def classify_public_facts(
    *,
    now: datetime | str | None = None,
    facts: Iterable[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Classify public facts into active / ended / retracted.

    * ``retracted`` -- the report was wrong / withdrawn (relation RETRACTS).
      This is distinct from a true fact whose condition ended later.
    * ``ended`` -- the fact did occur (history keeps it), but its condition was
      ended by a later public successor fact (``public_attributes.ends``) or
      an explicit ``effective_until`` in the public attributes.
    * ``active`` -- occurred and still stands as of ``now``.

    Only public reports are read: an undisclosed successor can never make an
    observer's visible state look "ended" (no leak through expiry labels).
    """
    now_dt = resolve_now(now)
    if facts is None:
        from ifrontier.services.world_facts_views import list_visible_facts

        facts = list_visible_facts(audience="public", as_of=now_dt)
    by_key: dict[str, dict[str, Any]] = {}
    for fact in facts:
        if not isinstance(fact, Mapping):
            continue
        key = str(fact.get("fact_key") or "")
        if not key:
            continue
        by_key[key] = dict(fact)
    results: list[dict[str, Any]] = []
    for key, fact in by_key.items():
        status = str(fact.get("status") or "").upper()
        publications = list(fact.get("publications") or [])
        corrections = [
            p for p in publications if str(p.get("relation") or "").upper() == "CORRECTS"
        ]
        retractions = [
            p for p in publications if str(p.get("relation") or "").upper() == "RETRACTS"
        ]
        reports = [
            p
            for p in publications
            if str(p.get("relation") or "").upper() in {"REPORTS", "CORRECTS"}
        ]
        disclosed = _parse_optional(fact.get("disclosed_at"))
        occurred = _parse_optional(fact.get("occurred_at"))
        symbols: set[str] = set()
        for item in [*(fact.get("scope") or []), fact.get("subject")]:
            if not isinstance(item, str) or not item:
                continue
            if item.startswith("company:"):
                suffix = item[len("company:") :].strip().upper()
                if suffix:
                    symbols.add(suffix)
            elif item.startswith("port:") or item.startswith("world:") or item.startswith("bank:"):
                continue
            elif item.replace("_", "").replace("-", "").isalnum() and item.upper() == item:
                symbols.add(item.upper())
        entry: dict[str, Any] = {
            "fact_key": key,
            "kind": "world_fact",
            "status": status,
            "state": "active",
            "occurred": status in {"PUBLISHED", "RETRACTED"},
            "report_error": False,
            "ended": False,
            "ended_by": None,
            "ended_at": None,
            "retracted_at": None,
            "reported_at": _iso(disclosed),
            "occurred_at": _iso(occurred),
            "disclosed_at": _iso(disclosed),
            "first_reported_at": _iso(
                min(
                    (
                        _parse_optional(p.get("disclosed_at"))
                        for p in publications
                        if _parse_optional(p.get("disclosed_at")) is not None
                    ),
                    default=None,
                )
            ),
            "summary": fact.get("summary") or "",
            "subject": fact.get("subject"),
            "scope": list(fact.get("scope") or []),
            "symbols": sorted(symbols),
            "market_reference": fact.get("market_reference") or {},
            "public_attributes": fact.get("public_attributes") or {},
            "news_variant_id": fact.get("news_variant_id"),
            "news_card_id": fact.get("news_card_id"),
            "version": fact.get("version"),
            "correction_count": len(corrections),
            "retraction_count": len(retractions),
            "contested": bool(fact.get("contested")),
            "report_count": len(reports) + len(corrections) + len(retractions),
        }
        if status == "RETRACTED":
            retract_pub = retractions[-1] if retractions else None
            retracted_at = _parse_optional((retract_pub or {}).get("disclosed_at"))
            entry.update(
                {
                    "state": "retracted",
                    "report_error": True,
                    "ended": False,
                    "retracted_at": _iso(retracted_at),
                    "retracted_summary": (retract_pub or {}).get("summary") or "",
                }
            )
        elif status == "PUBLISHED":
            ended_by: str | None = None
            ended_at: datetime | None = None
            for other_key, other in by_key.items():
                if other_key == key:
                    continue
                if str(other.get("status") or "").upper() != "PUBLISHED":
                    continue  # a retracted/wrong successor does not end a true state
                other_disclosed = _parse_optional(other.get("disclosed_at"))
                if other_disclosed is not None and other_disclosed > now_dt:
                    continue
                if key in _referenced_fact_keys(other):
                    candidate_at = _parse_optional(other.get("disclosed_at"))
                    if candidate_at is not None and (
                        ended_at is None or candidate_at < ended_at
                    ):
                        ended_by = other_key
                        ended_at = candidate_at
            until = _effective_until(fact)
            if until is not None and until <= now_dt:
                if ended_at is None or until < ended_at:
                    ended_by = ended_by or "effective_until"
                    ended_at = until
            if ended_by is not None:
                entry.update(
                    {
                        "state": "ended",
                        "ended": True,
                        "ended_by": ended_by,
                        "ended_at": _iso(ended_at),
                    }
                )
        else:
            entry.update({"state": "unknown"})
        results.append(entry)
    results.sort(
        key=lambda item: (
            str(item.get("disclosed_at") or ""),
            str(item.get("fact_key") or ""),
        )
    )
    return results


def evaluate_fact_lifecycle(
    fact_key: str,
    *,
    now: datetime | str | None = None,
) -> dict[str, Any] | None:
    """Public-only lifecycle for one fact identity (``None`` if not public)."""
    from ifrontier.services.world_facts_views import get_fact, list_visible_facts

    now_dt = resolve_now(now)
    fact = get_fact(fact_key, audience="public", as_of=now_dt)
    if fact is None:
        return None
    classified = classify_public_facts(
        now=now_dt, facts=list_visible_facts(audience="public", as_of=now_dt)
    )
    for entry in classified:
        if entry["fact_key"] == str(fact_key):
            return entry
    return None



__all__ = [
    "classify_public_facts",
    "evaluate_fact_lifecycle",
]
