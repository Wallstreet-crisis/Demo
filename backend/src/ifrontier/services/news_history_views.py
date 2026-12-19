"""History read views: current view, changes, paginated items and replay.

Uses the shared filtering/query core in :mod:`news_history`; the public
chronicle helpers come from :mod:`news_history_chronicle`.  Callers normally
import these through the ``news_history`` facade.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Mapping

from ifrontier.infra.sqlite import news_history as hist_db
from ifrontier.services import observer_history
from ifrontier.services.news_history import (
    DEFAULT_PAGE,
    MAX_PAGE,
    HistoryNotFoundError,
    HistoryValidationError,
    _company_items,
    _dt,
    _fact_publication_items,
    _fact_reports_safe,
    _iso,
    _news_items_at,
    _now,
    _page,
    _public_facts_safe,
    _short,
    _sort_items,
    build_current_state,
)
from ifrontier.services.news_history_chronicle import (
    _build_chronicle_events,
    _event_matches_target,
)

def get_current_view(
    observer: str,
    *,
    now: datetime | str | None = None,
    symbols: Iterable[str] | None = None,
    limit_topics: int = 3,
    obligations_limit: int = 10,
) -> dict[str, Any]:
    """Current important changes + still-valid state + urgent obligations."""
    now_dt = _now(now)
    changes_res = observer_history.build_change_groups(
        observer,
        now=now_dt,
        symbols=symbols,
        max_groups=max(1, min(5, int(limit_topics))),
    )
    relevant_symbols = {str(s).upper() for s in (symbols or []) if str(s or "").strip()}
    for group in changes_res["groups"]:
        relevant_symbols.update(group.get("symbols") or [])
    state = build_current_state(
        now=now_dt, symbols=sorted(relevant_symbols) or None, limit=6
    )
    obligations = observer_history.list_obligations(
        observer, now=now_dt, limit=obligations_limit
    )
    topics: list[dict[str, Any]] = []
    for group in changes_res["groups"]:
        conflict = bool(group.get("is_conflict"))
        stale = bool(group.get("stale"))
        topics.append(
            {
                "topic_id": group["group_id"],
                "source_group": group["source_group"],
                "title": group.get("headline") or group.get("topic") or "",
                "state": "conflict" if conflict else ("stale" if stale else "new"),
                "conflict": conflict,
                "counter_evidence": bool(group.get("counter_evidence")),
                "stale": stale,
                "changed_at": group.get("latest_at"),
                "symbols": group.get("symbols") or [],
                "summary": group.get("text") or group.get("headline") or "",
                "materials": group.get("materials") or [],
                "actions": [],
            }
        )
    more_count = int((changes_res.get("stats") or {}).get("omitted_groups") or 0)
    urgent = [o for o in obligations if o.get("overdue") or o.get("due_soon")][:3]
    return {
        "observer": observer,
        "as_of": _iso(now_dt),
        "changes_truncated": more_count > 0,
        "more_count": more_count,
        "topics": topics,
        "groups": changes_res["groups"],
        "current_state": state,
        "obligations": obligations,
        "urgent": urgent,
        "trigger": changes_res.get("trigger"),
        "stats": changes_res.get("stats") or {},
        "visibility": "OBSERVER",
    }


def _topic_from_group(group: Mapping[str, Any]) -> dict[str, Any]:
    conflict = bool(group.get("is_conflict"))
    stale = bool(group.get("stale"))
    return {
        "topic_id": group["group_id"],
        "source_group": group["source_group"],
        "title": group.get("headline") or group.get("topic") or "",
        "state": "conflict" if conflict else ("stale" if stale else "new"),
        "conflict": conflict,
        "counter_evidence": bool(group.get("counter_evidence")),
        "stale": stale,
        "changed_at": group.get("latest_at"),
        "symbols": group.get("symbols") or [],
        "summary": group.get("text") or group.get("headline") or "",
        "materials": group.get("materials") or [],
        "actions": [],
    }


def get_changes(
    observer: str,
    *,
    now: datetime | str | None = None,
    symbols: Iterable[str] | None = None,
    since: datetime | str | None = None,
    limit: int = 3,
) -> dict[str, Any]:
    """Current relevant changes grouped by source (conflict kept as one topic)."""
    now_dt = _now(now)
    res = observer_history.build_change_groups(
        observer,
        now=now_dt,
        symbols=symbols,
        since=since,
        max_groups=max(1, min(5, int(limit))),
    )
    topics = [_topic_from_group(g) for g in res["groups"]]
    more_count = int((res.get("stats") or {}).get("omitted_groups") or 0)
    return {
        "observer": observer,
        "as_of": _iso(now_dt),
        "window": res.get("window"),
        "changed": bool(res.get("changed")),
        "topics": topics,
        "groups": res["groups"],
        "trigger": res.get("trigger"),
        "more_count": more_count,
        "stats": res.get("stats") or {},
        "visibility": "OBSERVER",
    }


def _resolve_event_target(target: str) -> tuple[str, str]:
    t = str(target or "").strip()
    if not t:
        raise HistoryValidationError("event target is required")
    for prefix, kind in (
        ("fact:", "fact"),
        ("card:", "card"),
        ("variant:", "variant"),
        ("instance:", "instance"),
        ("event:", "event"),
        ("source:", "card"),
        ("person:", "person"),
    ):
        if t.startswith(prefix):
            return kind, t[len(prefix) :]
    # Default resolution: public fact key first, then card id, then instance.
    public_keys = {str(f.get("fact_key") or "") for f in _public_facts_safe(_now(None))}
    if t in public_keys:
        return "fact", t
    try:
        row = hist_db.get_connection().execute(
            "SELECT 1 FROM news WHERE card_id = ? LIMIT 1", (t,)
        ).fetchone()
        if row is not None:
            return "card", t
    except Exception:
        pass
    try:
        row = hist_db.get_connection().execute(
            "SELECT 1 FROM world_plot_instances WHERE instance_id = ? LIMIT 1", (t,)
        ).fetchone()
        if row is not None:
            return "instance", t
    except Exception:
        pass
    return "fact", t


def _event_fact_and_cards(
    kind: str, value: str, now_dt: datetime
) -> tuple[list[str], set[str], set[str]]:
    """Return (fact_keys, card_ids, variant_ids) linked to an event target."""
    public_facts = _public_facts_safe(now_dt)
    public_by_key = {str(f.get("fact_key") or ""): f for f in public_facts}
    fact_keys: list[str] = []
    cards: set[str] = set()
    variants: set[str] = set()
    if kind == "event":
        kind, value = _resolve_event_target(value)
    if kind == "variant":
        variants.add(value)
        try:
            row = hist_db.get_connection().execute(
                "SELECT card_id FROM news WHERE variant_id = ? LIMIT 1", (value,)
            ).fetchone()
            if row is not None:
                cards.add(str(row["card_id"]))
        except Exception:
            pass
    if kind == "instance":
        for inst in _public_instances_safe():
            if str(inst.get("instance_id")) == value:
                for key in (inst.get("occurred_fact_key"), inst.get("aftermath_fact_key")):
                    if key and str(key) in public_by_key:
                        fact_keys.append(str(key))
                if inst.get("card_id"):
                    cards.add(str(inst["card_id"]))
                break
    elif kind == "fact":
        if value in public_by_key:
            fact_keys.append(value)
    elif kind == "card":
        cards.add(value)
        for key, fact in public_by_key.items():
            for pub in _fact_reports_safe(key, now_dt):
                if str(pub.get("news_card_id") or "") == value:
                    fact_keys.append(key)
                    break
    for key in fact_keys:
        for pub in _fact_reports_safe(key, now_dt):
            if pub.get("news_card_id"):
                cards.add(str(pub["news_card_id"]))
            if pub.get("news_variant_id"):
                variants.add(str(pub["news_variant_id"]))
    return list(dict.fromkeys(fact_keys)), cards, variants


def _event_summary_for(kind: str, value: str, now_dt: datetime, target: str) -> dict[str, Any] | None:
    built = _build_chronicle_events(now_dt=now_dt)
    candidates = [target]
    if kind == "fact":
        candidates.append(f"fact:{value}")
    elif kind == "instance":
        candidates.append(f"instance:{value}")
    elif kind == "card":
        candidates.append(f"card:{value}")
    for event in built["events"]:
        if any(_event_matches_target(event, cand) for cand in candidates if cand):
            return event
    for event in built["events"]:
        if _event_matches_target(event, target):
            return event
    return None


def list_history(
    observer: str,
    *,
    view: str = "time",
    target: str | None = None,
    now: datetime | str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_PAGE,
) -> dict[str, Any]:
    """Paginated personal history (company / person / event / time).

    Every item is already filtered for this observer (own receipts/deliveries,
    public broadcasts, public facts, public disclosures, own contracts/trades).
    The keyset cursor is bound to the view and target, so paging stays stable
    even while older/newer records exist beyond the page.
    """
    now_dt = _now(now)
    view = str(view or "time").strip().lower()
    if view not in {"time", "company", "person", "event"}:
        raise HistoryValidationError("view must be one of time, company, person, event")
    target_clean = str(target or "").strip()
    if view in {"company", "person", "event"} and not target_clean:
        raise HistoryValidationError(f"target is required for view={view}")
    page_limit = max(1, min(MAX_PAGE, int(limit or DEFAULT_PAGE)))
    page_size_hint = max(40, page_limit * 4)
    scope = f"items:{view}:{target_clean or '-'}"

    base_news = _news_items_at(observer, now_dt, limit=page_size_hint)
    facts: list[dict[str, Any]] = []
    companies: list[dict[str, Any]] = []
    personal: list[dict[str, Any]] = []
    event_summary: dict[str, Any] | None = None

    if view == "time":
        facts = _fact_publication_items(cutoff=now_dt, limit=page_size_hint)
        companies = _company_items(cutoff=now_dt, limit=page_size_hint)
        personal = observer_history.list_personal_experiences(
            observer, now=now_dt, limit=max(20, page_limit * 2)
        )
        items = [*base_news, *facts, *companies, *personal]
    elif view == "company":
        symbol = target_clean.upper()
        base = [it for it in base_news if symbol in (it.get("symbols") or [])]
        facts = _fact_publication_items(cutoff=now_dt, symbols=[symbol], limit=page_size_hint)
        companies = _company_items(cutoff=now_dt, symbols=[symbol], limit=page_size_hint)
        personal = [
            it
            for it in observer_history.list_personal_experiences(
                observer, now=now_dt, symbols=[symbol], limit=max(20, page_limit * 2)
            )
            if it.get("kind") == "trade" or symbol in (it.get("symbols") or [])
        ]
        items = [*base, *facts, *companies, *personal]
    elif view == "person":
        actor = target_clean
        is_self = str(actor) == str(observer)
        base = [
            it
            for it in base_news
            if str(it.get("author_id") or "") == actor
            or str(it.get("publisher_id") or "") == actor
            or (is_self and True)
            or actor in (it.get("extra", {}) or {}).get("from_actor_ids", [])
        ]
        # Own contracts involving the target person (never another player's).
        own_contracts = hist_db.observer_contracts(observer, limit=120)
        involved = [
            c for c in own_contracts
            if any(str(p) == actor for p in (c.get("parties") or []))
            or str(c.get("creator_id") or "") == actor
        ]
        if is_self:
            personal = observer_history.list_personal_experiences(
                observer, now=now_dt, limit=max(20, page_limit * 2)
            )
        else:
            events = hist_db.contract_events(
                [c["contract_id"] for c in involved], limit=max(20, page_limit * 2)
            )
            titles = {c["contract_id"]: c.get("title") or c["contract_id"] for c in involved}
            personal = []
            for ev in events:
                ts = _dt(ev.get("occurred_at"))
                if ts is None or ts > now_dt:
                    continue
                etype = str(ev.get("event_type") or "")
                canonical = (
                    etype[len("EventType.") :].lower().replace("_", ".")
                    if etype.startswith("EventType.")
                    else etype
                )
                label = observer_history._CONTRACT_EVENT_LABELS.get(canonical, canonical)
                title = titles.get(ev["contract_id"], ev["contract_id"])
                personal.append(
                    {
                        "item_id": f"contract_event:{ev['event_id']}",
                        "kind": "contract_event",
                        "ts": _iso(ts),
                        "occurred_at": _iso(ts),
                        "text": f"与 {actor} 的合约《{title}》{label}（{_iso(ts)}）",
                        "title": f"合约{label}",
                        "symbols": [],
                        "source": {"type": "contract_event", "id": ev["event_id"]},
                    }
                )
        items = [*base, *personal]
    else:  # event
        kind, value = _resolve_event_target(target_clean)
        fact_keys, cards, variants = _event_fact_and_cards(kind, value, now_dt)
        if not fact_keys and not cards and not variants:
            raise HistoryNotFoundError("event not found or not visible")
        base = [
            it
            for it in _news_items_at(observer, now_dt, limit=max(200, page_size_hint))
            if it.get("variant_id") in variants
            or it.get("card_id") in cards
        ]
        if fact_keys:
            facts = _fact_publication_items(
                cutoff=now_dt, fact_keys=fact_keys, limit=max(100, page_size_hint)
            )
        else:
            facts = []
        event_summary = _event_summary_for(kind, value, now_dt, target_clean)
        if event_summary and not fact_keys and not cards:
            fact_keys = list(event_summary.get("fact_keys") or [])
            cards = set(event_summary.get("card_ids") or [])
        items = [*base, *facts]

    page = _page(items, limit=page_limit, cursor=cursor, scope=scope)
    result: dict[str, Any] = {
        "observer": observer,
        "view": view,
        "target": target_clean or None,
        "as_of": _iso(now_dt),
        "items": page["items"],
        "next_cursor": page["next_cursor"],
        "has_more": page["has_more"],
        "returned": page["returned"],
        "visibility": "OBSERVER",
        "no_llm": True,
    }
    if view == "event":
        result["event"] = event_summary
    return result


# ---------------------------------------------------------------------------
# Point-in-time replay: what the observer could know at a past cutoff
# ---------------------------------------------------------------------------


def get_known_at(
    observer: str,
    *,
    as_of: datetime | str | None,
    now: datetime | str | None = None,
    symbols: Iterable[str] | None = None,
    limit: int = DEFAULT_PAGE,
    cursor: str | None = None,
    include_later: bool = False,
    later_limit: int | None = None,
    later_cursor: str | None = None,
) -> dict[str, Any]:
    """Materials the observer could know at ``as_of`` (never later ones).

    Public materials are knowable from their public disclosure/broadcast time;
    private materials only from the observer's own receipt/delivery.  A hidden
    fact, an undisclosed transition or a later correction never appears early.
    ``later_learned`` (optional) lists items known now that were not knowable
    at ``as_of``; it is returned separately and never mixed into ``items``.
    """
    now_dt = _now(now)
    cutoff = _dt(as_of)
    if cutoff is None:
        raise HistoryValidationError("as_of is required")
    if cutoff > now_dt:
        cutoff = now_dt
    page_limit = max(1, min(MAX_PAGE, int(limit or DEFAULT_PAGE)))
    wanted = {str(s).upper() for s in (symbols or []) if str(s or "").strip()}
    hint = max(60, page_limit * 4)
    news = _news_items_at(observer, cutoff, limit=hint)
    facts = _fact_publication_items(cutoff=cutoff, limit=hint)
    companies = _company_items(cutoff=cutoff, limit=hint)
    if wanted:
        news = [it for it in news if set(it.get("symbols") or []) & wanted]
        facts = [it for it in facts if set(it.get("symbols") or []) & wanted]
        companies = [it for it in companies if set(it.get("symbols") or []) & wanted]
    items_at_cutoff = [*news, *facts, *companies]
    scope = f"at:{_iso(cutoff)}:{','.join(sorted(wanted)) or '-'}"
    page = _page(items_at_cutoff, limit=page_limit, cursor=cursor, scope=scope)
    result: dict[str, Any] = {
        "observer": observer,
        "as_of": _iso(cutoff),
        "room_now": _iso(now_dt),
        "clamped_to_now": bool(_dt(as_of) and _dt(as_of) > now_dt),
        "symbols": sorted(wanted),
        "items": page["items"],
        "next_cursor": page["next_cursor"],
        "has_more": page["has_more"],
        "returned": page["returned"],
        "visibility": "OBSERVER",
        "replay_only": True,
        "no_llm": True,
    }
    if include_later:
        l_limit = max(1, min(MAX_PAGE, int(later_limit or page_limit)))
        known_ids = {
            str(it["item_id"]) for it in _sort_items(items_at_cutoff)
        }
        # Recompute the "now" set with the same filters; later = known now but
        # not knowable at the cutoff (new arrivals, later disclosures).
        now_scope = f"at-now:{','.join(sorted(wanted)) or '-'}"
        now_items = _sort_items(
            [
                *_news_items_at(observer, now_dt, limit=max(100, hint)),
                *_fact_publication_items(cutoff=now_dt, limit=max(100, hint)),
                *_company_items(cutoff=now_dt, limit=max(100, hint)),
            ]
        )
        if wanted:
            now_items = [it for it in now_items if set(it.get("symbols") or []) & wanted]
        later_items = [
            it
            for it in now_items
            if str(it["item_id"]) not in known_ids
            and str(it.get("ts") or "") > str(_iso(cutoff) or "")
        ]
        later_page = _page(
            later_items,
            limit=l_limit,
            cursor=later_cursor,
            scope=f"at-later:{_iso(cutoff)}:{','.join(sorted(wanted)) or '-'}",
        )
        result["later_learned"] = later_page["items"]
        result["later_next_cursor"] = later_page["next_cursor"]
        result["later_has_more"] = later_page["has_more"]
        result["later_returned"] = later_page["returned"]
    return result




__all__ = [
    "get_current_view",
    "get_changes",
    "list_history",
    "get_known_at",
]
