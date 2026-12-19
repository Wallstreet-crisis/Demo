"""Public chronicle, deterministic personal review and offline summary.

Only public facts/broadcasts/company disclosures feed the chronicle; personal
review and offline summary additionally read the observer's own records.  All
text is assembled offline (zero LLM) and never invents outcomes or causality.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

from ifrontier.infra.sqlite import news_history as hist_db
from ifrontier.services import news_lifecycle as lifecycle
from ifrontier.services import observer_history
from ifrontier.services.news_history import (
    DEFAULT_PAGE,
    MAX_PAGE,
    HistoryNotFoundError,
    HistoryValidationError,
    StateLabel,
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

def _public_instances_safe() -> list[dict[str, Any]]:
    try:
        rows = hist_db.get_connection().execute(
            "SELECT instance_id, template_key, sequence, occurred_fact_key, "
            "aftermath_fact_key, card_id, status FROM world_plot_instances "
            "ORDER BY template_key ASC, sequence ASC LIMIT 200"
        ).fetchall()
    except Exception:
        return []
    return [dict(row) for row in rows]


def _build_chronicle_events(
    *, now_dt: datetime, max_reports_per_event: int = 20, broadcast_limit: int = 1500
) -> dict[str, Any]:
    classified = []
    try:
        classified = lifecycle.classify_public_facts(now=now_dt)
    except Exception:
        classified = []
    facts_by_key = {str(f["fact_key"]): f for f in classified}
    instances = _public_instances_safe()
    fact_to_instance: dict[str, dict[str, Any]] = {}
    instances_public: dict[str, list[str]] = {}
    for inst in instances:
        keys = [
            str(k)
            for k in (inst.get("occurred_fact_key"), inst.get("aftermath_fact_key"))
            if k and str(k) in facts_by_key
        ]
        if not keys:
            continue
        for key in keys:
            fact_to_instance[key] = inst
        instances_public[str(inst["instance_id"])] = keys
    facts_to_cards: dict[str, set[str]] = {}
    facts_to_variants: dict[str, set[str]] = {}
    card_to_fact: dict[str, str] = {}
    variant_to_fact: dict[str, str] = {}
    events: dict[str, dict[str, Any]] = {}

    def _event_for_fact(fact_key: str) -> dict[str, Any]:
        inst = fact_to_instance.get(fact_key)
        event_key = f"instance:{inst['instance_id']}" if inst else f"event:{fact_key}"
        event = events.get(event_key)
        if event is None:
            event = {
                "event_key": event_key,
                "kind": "world_event",
                "title": "",
                "symbols": set(),
                "scope": set(),
                "subjects": set(),
                "fact_keys": [],
                "instance": (
                    {
                        "instance_id": str(inst["instance_id"]),
                        "template_key": str(inst.get("template_key") or ""),
                        "sequence": int(inst.get("sequence") or 0),
                    }
                    if inst
                    else None
                ),
                "card_ids": set(),
                "reports": {},
                "occurred_at": None,
                "first_public_at": None,
                "latest_public_at": None,
                "state": "reported",
                "ended_by": None,
                "ended_at": None,
                "retracted_at": None,
                "correction_count": 0,
                "retraction_count": 0,
                "report_count": 0,
                "contested": False,
                "visibility": "PUBLIC",
                "source": {"type": "public_fact"},
            }
            events[event_key] = event
        return event

    def _add_report(
        event: dict[str, Any],
        *,
        key: str,
        relation: str,
        text: str,
        public_at: datetime | None,
        variant_id: str | None = None,
        author_id: str = "",
        published_at: datetime | None = None,
        is_correction: bool = False,
        source_type: str = "publication",
    ) -> None:
        if public_at is None:
            return
        report = event["reports"].get(key)
        if report is None:
            report = {
                "report_key": key,
                "variant_id": variant_id,
                "relation": relation,
                "text": text,
                "public_at": _iso(public_at),
                "published_at": _iso(published_at),
                "author_id": author_id,
                "is_correction": bool(is_correction or relation == "CORRECTS"),
                "source_type": source_type,
                "mentions": 0,
            }
            event["reports"][key] = report
        report["mentions"] = int(report.get("mentions") or 0) + 1
        if public_at is not None and (
            event["first_public_at"] is None or public_at < event["first_public_at"]
        ):
            event["first_public_at"] = public_at
        if public_at is not None and (
            event["latest_public_at"] is None or public_at > event["latest_public_at"]
        ):
            event["latest_public_at"] = public_at

    # 1) Public facts and their approved publications.
    for key, fact in facts_by_key.items():
        event = _event_for_fact(key)
        inst = fact_to_instance.get(key)
        if inst is not None and event.get("instance"):
            event["instance"] = {
                "instance_id": str(inst["instance_id"]),
                "template_key": str(inst.get("template_key") or ""),
                "sequence": int(inst.get("sequence") or 0),
            }
        event["fact_keys"].append(key)
        event["symbols"].update(fact.get("symbols") or [])
        event["scope"].update(fact.get("scope") or [])
        if fact.get("subject"):
            event["subjects"].add(str(fact["subject"]))
        occurred = _dt(fact.get("occurred_at"))
        if occurred is not None and (
            event["occurred_at"] is None or occurred < event["occurred_at"]
        ):
            event["occurred_at"] = occurred
        if not event["title"]:
            event["title"] = _short(fact.get("summary") or key, 80)
        if fact.get("contested"):
            event["contested"] = True
        for pub in _fact_reports_safe(key, now_dt):
            disclosed = _dt(pub.get("disclosed_at"))
            if disclosed is None or disclosed > now_dt:
                continue
            relation = str(pub.get("relation") or "REPORTS").upper()
            variant_id = str(pub.get("news_variant_id") or "") or None
            card_id = str(pub.get("news_card_id") or "") or None
            if card_id:
                facts_to_cards.setdefault(key, set()).add(card_id)
                card_to_fact.setdefault(card_id, key)
                event["card_ids"].add(card_id)
            if variant_id:
                facts_to_variants.setdefault(key, set()).add(variant_id)
                variant_to_fact.setdefault(variant_id, key)
            report_key = f"variant:{variant_id}" if variant_id else f"pub:{key}:{pub.get('version')}:{relation}"
            _add_report(
                event,
                key=report_key,
                relation=relation,
                text=str(pub.get("summary") or ""),
                public_at=disclosed,
                variant_id=variant_id,
                is_correction=relation == "CORRECTS",
                source_type="publication",
            )
            if relation == "CORRECTS":
                event["correction_count"] += 1
            if relation == "RETRACTS":
                event["retraction_count"] += 1
            if relation == "CONTRADICTS":
                event["contested"] = True

    # 2) Public broadcasts: attach to a fact/instance event or create a source event.
    broadcasts = hist_db.public_broadcast_events(
        end=_iso(now_dt), limit=broadcast_limit, ascending=True
    )
    broadcast_variants = [
        {"variant_id": b["variant_id"], "public_at": b["occurred_at"], "card_id": b["card_id"]}
        for b in broadcasts
        if b.get("variant_id")
    ]
    safe_map = {
        row["variant_id"]: row
        for row in hist_db.safe_variant_rows(
            [b["variant_id"] for b in broadcast_variants]
        )
    }
    for entry in broadcast_variants:
        vid = entry["variant_id"]
        safe = safe_map.get(vid)
        if safe is None:
            continue
        public_dt = _dt(entry["public_at"])
        if public_dt is None or public_dt > now_dt:
            continue
        card_id = safe["card_id"] or entry["card_id"]
        fact_key = variant_to_fact.get(vid) or card_to_fact.get(card_id)
        if fact_key and fact_key in facts_by_key:
            event = _event_for_fact(fact_key)
            event["card_ids"].add(card_id)
            key = f"variant:{vid}"
            _add_report(
                event,
                key=key,
                relation="CORRECTS" if safe.get("parent_variant_id") else "REPORTS",
                text=safe.get("text") or "",
                public_at=public_dt,
                variant_id=vid,
                author_id=safe.get("author_id") or "",
                published_at=_dt(safe.get("published_at")),
                is_correction=bool(safe.get("parent_variant_id")),
                source_type="broadcast",
            )
            if safe.get("parent_variant_id"):
                event["correction_count"] += 1
                event["contested"] = bool(event["contested"] or event["reports"][key]["is_correction"])
            continue
        # No public fact link: one public source-report event per card.
        event_key = f"source:{card_id}"
        event = events.get(event_key)
        if event is None:
            event = {
                "event_key": event_key,
                "kind": "public_report",
                "title": _short(safe.get("text"), 80),
                "symbols": set(),
                "scope": set(),
                "subjects": set(),
                "fact_keys": [],
                "instance": None,
                "card_ids": {card_id},
                "reports": {},
                "occurred_at": None,
                "first_public_at": None,
                "latest_public_at": None,
                "state": "reported",
                "ended_by": None,
                "ended_at": None,
                "retracted_at": None,
                "correction_count": 0,
                "retraction_count": 0,
                "report_count": 0,
                "contested": False,
                "visibility": "PUBLIC",
                "source": {"type": "public_broadcast"},
            }
            events[event_key] = event
        event["symbols"].update(safe.get("symbols") or [])
        event["card_ids"].add(card_id)
        key = f"variant:{vid}"
        _add_report(
            event,
            key=key,
            relation="REPORTS",
            text=safe.get("text") or "",
            public_at=public_dt,
            variant_id=vid,
            author_id=safe.get("author_id") or "",
            published_at=_dt(safe.get("published_at")),
            is_correction=bool(safe.get("parent_variant_id")),
            source_type="broadcast",
        )

    # 3) Finalize states, counts and bounded report lists.
    events_by_identity: dict[str, dict[str, Any]] = {}
    for event in events.values():
        reports = sorted(
            event["reports"].values(),
            key=lambda r: (str(r.get("public_at") or ""), str(r.get("report_key") or "")),
        )
        event["report_count"] = len(reports)
        event["reports"] = reports[-max_reports_per_event:]
        if event["instance"]:
            instance_id = event["instance"]["instance_id"]
            event["source"] = {
                "type": "world_plot_instance",
                "id": instance_id,
                "fact_keys": sorted(event["fact_keys"]),
            }
            # Title prefers the first-occurring fact's summary.
            ordered_facts = sorted(
                (facts_by_key[k] for k in event["fact_keys"] if k in facts_by_key),
                key=lambda f: str(f.get("occurred_at") or f.get("disclosed_at") or ""),
            )
            if ordered_facts:
                event["title"] = _short(ordered_facts[0].get("summary") or event["title"], 80)
        elif event["fact_keys"]:
            event["source"] = {"type": "world_fact", "id": event["fact_keys"][0]}
        fact_states = [str(facts_by_key[k].get("state")) for k in event["fact_keys"] if k in facts_by_key]
        if fact_states:
            if "active" in fact_states:
                event["state"] = "active"
            elif "ended" in fact_states:
                event["state"] = "ended"
            elif all(s == "retracted" for s in fact_states):
                event["state"] = "retracted"
            else:
                event["state"] = "reported"
            ended = [
                facts_by_key[k] for k in event["fact_keys"]
                if k in facts_by_key and facts_by_key[k].get("ended")
            ]
            if ended:
                first = sorted(ended, key=lambda f: str(f.get("disclosed_at") or ""))[0]
                event["ended_by"] = first.get("ended_by")
                event["ended_at"] = first.get("ended_at")
            retracted = [
                facts_by_key[k] for k in event["fact_keys"]
                if k in facts_by_key and facts_by_key[k].get("state") == "retracted"
            ]
            if retracted and event["state"] == "retracted":
                event["retracted_at"] = retracted[0].get("retracted_at")
                event["correction_count"] = max(event["correction_count"], 1)
        event["symbols"] = sorted(event["symbols"])
        event["scope"] = sorted(event["scope"])
        event["subjects"] = sorted(event["subjects"])
        event["card_ids"] = sorted(event["card_ids"])
        event["occurred_at"] = _iso(event["occurred_at"])
        event["first_public_at"] = _iso(event["first_public_at"])
        event["latest_public_at"] = _iso(event["latest_public_at"])
        event["ended_at"] = _iso(event["ended_at"])
        event["retracted_at"] = _iso(event["retracted_at"])
        event["state_label"] = StateLabel.get(str(event["state"]), str(event["state"]))
        event["visibility"] = "PUBLIC"
        event["event_id"] = str(event["event_key"])
        # Keyset pagination keys (first public evidence time is the event's
        # stable position in the public chronicle).
        event["item_id"] = str(event["event_key"])
        event["ts"] = str(event["first_public_at"] or "")
        events_by_identity[str(event["event_key"])] = event
    ordered = sorted(
        events_by_identity.values(),
        key=lambda e: (str(e.get("first_public_at") or ""), str(e.get("event_key") or "")),
        reverse=True,
    )
    return {
        "events": ordered,
        "stats": {
            "public_facts": len(facts_by_key),
            "public_instances": len(instances_public),
            "public_broadcasts": len(broadcasts),
            "events": len(ordered),
        },
    }


def _event_matches_target(event: Mapping[str, Any], target: str) -> bool:
    t = str(target or "").strip()
    if not t:
        return True
    candidates = {
        str(event.get("event_key") or ""),
        str(event.get("event_id") or ""),
        *(str(k) for k in event.get("fact_keys") or []),
        *(str(k) for k in event.get("card_ids") or []),
        *(str(k) for k in event.get("scope") or []),
        *(str(k) for k in event.get("subjects") or []),
    }
    instance = event.get("instance") or {}
    if instance.get("instance_id"):
        candidates.add(str(instance["instance_id"]))
        candidates.add(f"instance:{instance['instance_id']}")
    if t.startswith(("event:", "fact:", "card:", "source:", "instance:")):
        candidates.add(t)
        candidates.add(t.split(":", 1)[1])
    return t in candidates


def build_public_chronicle(
    *,
    now: datetime | str | None = None,
    target: str | None = None,
    symbols: Iterable[str] | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_PAGE,
) -> dict[str, Any]:
    """Public-only event chronicle (two real wars vs ten reports of one war).

    A recurring instance (``world_plot_instances``) or a distinct public fact
    key is one event; public reports/versions only increment that event's
    ``report_count`` and never create extra events for the same occurrence.
    Only publicly disclosed facts, public broadcasts and approved company
    disclosures are read -- no receipts, no private counts, no internal state.
    """
    now_dt = _now(now)
    built = _build_chronicle_events(now_dt=now_dt)
    wanted = {str(s).upper() for s in (symbols or []) if str(s or "").strip()}
    events = []
    for event in built["events"]:
        if target and not _event_matches_target(event, target):
            continue
        if wanted and not (set(event.get("symbols") or []) & wanted):
            continue
        events.append(event)
    scope = f"chronicle:{target or '-'}:{','.join(sorted(wanted)) or '-'}"
    page = _page(events, limit=limit, cursor=cursor, scope=scope)
    return {
        "as_of": _iso(now_dt),
        "generated_from": ["public_facts", "public_broadcasts", "approved_company_disclosures"],
        "visibility": "PUBLIC",
        "events": page["items"],
        "next_cursor": page["next_cursor"],
        "has_more": page["has_more"],
        "returned": page["returned"],
        "stats": built["stats"],
        "no_llm": True,
    }


def build_personal_review(
    observer: str,
    *,
    now: datetime | str | None = None,
    limit: int = 12,
) -> dict[str, Any]:
    """Offline deterministic review: choices, later disclosures, open items.

    No LLM, no invented causality, no omniscient ending and no win/loss score.
    Every line is assembled from recorded choices (own trades/contract events)
    and materials that were actually knowable, with their real dates; an old
    loss is never turned into a permanent prohibition.
    """
    now_dt = _now(now)
    limit = max(1, min(30, int(limit)))
    experiences = observer_history.list_personal_experiences(
        observer, now=now_dt, limit=max(20, limit * 2)
    )
    choices = experiences[:limit]
    obligations = observer_history.list_obligations(observer, now=now_dt, limit=10)
    positions = hist_db.observer_positions(observer)
    open_orders = hist_db.observer_open_orders(observer, limit=20)
    action_symbols: set[str] = set(positions)
    for order in open_orders:
        action_symbols.add(str(order.get("symbol") or "").upper())
    action_symbols.update(str(c.get("symbol") or "").upper() for c in choices if c.get("symbol"))
    wanted = {s for s in action_symbols if s}

    news = _news_items_at(observer, now_dt, limit=120)
    facts = _fact_publication_items(cutoff=now_dt, limit=120)
    companies = _company_items(cutoff=now_dt, limit=120)
    if wanted:
        relevant_facts = [it for it in facts if set(it.get("symbols") or []) & wanted]
    else:
        relevant_facts = list(facts)
    relevant_news = [it for it in news if not wanted or set(it.get("symbols") or []) & wanted]
    # Materials this observer actually received/legally saw around the relevant
    # symbols (private receipts included); this is the "known then" side that
    # the public chronicle must never show.
    known_materials = [
        {
            "item_id": it["item_id"],
            "kind": it["kind"],
            "ts": it["ts"],
            "title": it.get("title"),
            "text": it.get("text"),
            "source": it.get("source"),
            "visibility": it.get("visibility"),
        }
        for it in relevant_news[:8]
    ]

    # --- turning points: real public ends/retractions + own key actions ------
    turning: list[dict[str, Any]] = []
    try:
        classified = lifecycle.classify_public_facts(now=now_dt)
    except Exception:
        classified = []
    for fact in classified:
        if str(fact.get("state")) not in {"ended", "retracted"}:
            continue
        if wanted and not (set(fact.get("symbols") or []) & wanted):
            continue
        at = _iso(_dt(fact.get("retracted_at")) or _dt(fact.get("ended_at")) or _dt(fact.get("disclosed_at")))
        label = StateLabel.get(str(fact.get("state")), str(fact.get("state")))
        text = f"{at} {label}：{fact.get('summary') or fact.get('fact_key')}"
        if fact.get("ended_by"):
            text += f"（由 {fact['ended_by']} 结束）"
        turning.append(
            {
                "at": at,
                "kind": "public_fact_" + str(fact.get("state")),
                "text": text,
                "source": {"type": "public_fact", "id": fact["fact_key"]},
            }
        )
    seen_actions: set[str] = set()
    for item in choices:
        if item["kind"] != "trade":
            continue
        symbol = str(item.get("symbol") or "")
        if not symbol or symbol in seen_actions:
            continue
        seen_actions.add(symbol)
        turning.append(
            {
                "at": item.get("ts"),
                "kind": "first_trade_in_symbol",
                "text": f"{item.get('ts')} 你在 {symbol} 的首笔记录：{item.get('title')}",
                "source": item.get("source"),
            }
        )
        if len(seen_actions) >= 3:
            break
    for item in obligations:
        if item.get("deadline") and (item.get("overdue") or item.get("due_soon")):
            turning.append(
                {
                    "at": item.get("deadline"),
                    "kind": "obligation",
                    "text": item.get("text"),
                    "source": item.get("source"),
                }
            )
    turning.sort(key=lambda it: (str(it.get("at") or ""), str(it.get("kind") or "")), reverse=True)
    turning = turning[: max(1, min(8, limit))]

    # --- later learned: disclosures/receipts after the observer's own action -
    later: list[dict[str, Any]] = []
    action_items = [it for it in choices if it.get("ts")][:3]
    for action in action_items:
        action_at = _dt(action.get("ts"))
        if action_at is None:
            continue
        symbol = str(action.get("symbol") or "").upper()
        scope_symbols = {symbol} if symbol else set(wanted)
        if not scope_symbols:
            continue
        for item in [*relevant_facts, *relevant_news, *companies]:
            it_dt = _dt(item.get("ts"))
            if it_dt is None or it_dt <= action_at:
                continue
            overlap = set(item.get("symbols") or []) & scope_symbols
            if not overlap:
                continue
            later.append(
                {
                    "after_action": action.get("item_id"),
                    "action_at": _iso(action_at),
                    "at": _iso(it_dt),
                    "kind": item.get("kind"),
                    "text": f"后来（{_iso(it_dt)}）：{_short(item.get('title') or item.get('text'), 90)}",
                    "source": item.get("source"),
                }
            )
    later.sort(key=lambda it: (str(it.get("at") or ""), str(it.get("after_action") or "")), reverse=True)
    # De-duplicate by (after_action, source id, at).
    seen_later: set[tuple[str, str, str]] = set()
    later_unique: list[dict[str, Any]] = []
    for entry in later:
        key = (
            str(entry.get("after_action")),
            str((entry.get("source") or {}).get("id")),
            str(entry.get("at")),
        )
        if key in seen_later:
            continue
        seen_later.add(key)
        later_unique.append(entry)
    later_unique = later_unique[: max(1, min(8, limit))]

    still_open = {
        "obligations": obligations,
        "positions": positions,
        "open_orders": open_orders,
    }
    state = build_current_state(now=now_dt, symbols=sorted(wanted) or None, limit=5)

    # --- deterministic text (conditional; nothing is invented) ---------------
    parts: list[str] = [f"【个人回顾】截至 {_iso(now_dt)}。"]
    if choices:
        parts.append(
            "你的记录："
            + "；".join(str(c.get("text") or "").strip() for c in choices[:4])
            + "。"
        )
    else:
        parts.append("本局暂无你本人的成交或合约记录。")
    if known_materials:
        parts.append(
            "你收到的材料："
            + "；".join(_short(m.get("text") or m.get("title"), 60) for m in known_materials[:2])
            + "。"
        )
    if later_unique:
        parts.append(
            "后来才知道："
            + "；".join(str(x.get("text") or "") for x in later_unique[:3])
            + "。"
        )
    if turning:
        parts.append("本局转折：" + "；".join(str(t.get("text") or "") for t in turning[:3]) + "。")
    if obligations:
        parts.append(
            "仍未结束："
            + "；".join(str(o.get("text") or "") for o in obligations[:3])
            + "。"
        )
    elif state.get("items"):
        parts.append("当前可见状态：" + str(state.get("text") or "") + "。")
    else:
        parts.append("当前没有已知的未结束事项。")
    parts.append("以上仅列记录到的选择与当时/现在可核对材料，不作胜负评价，也不构成永久禁令。")
    text = "".join(parts)

    return {
        "observer": observer,
        "as_of": _iso(now_dt),
        "choices": choices,
        "known_materials": known_materials,
        "later_learned": later_unique,
        "turning_points": turning,
        "still_open": still_open,
        "current_state": state,
        "text": text,
        "no_llm": True,
        "generated_from": [
            "own_ledger_trades",
            "own_contract_events",
            "own_contracts",
            "observer_known_news",
            "public_facts",
            "public_company_disclosures",
        ],
        "visibility": "OBSERVER",
    }


# ---------------------------------------------------------------------------
# Offline summary
# ---------------------------------------------------------------------------


def build_offline_summary(
    observer: str,
    *,
    now: datetime | str | None = None,
    since: datetime | str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_PAGE,
    state_limit: int = 5,
    obligations_limit: int = 8,
) -> dict[str, Any]:
    """What changed while away, what is still open and what is most urgent.

    Bounded: reads knowledge arrivals/disclosures in ``[since, now]`` only plus
    the observer's own open items.  It never replays every war article and
    never exposes hidden state.  ``changes`` is keyset-paginated; pass an
    explicit ``since`` to keep one cursor valid across calls.
    """
    now_dt = _now(now)
    since_dt = _dt(since)
    if since_dt is None:
        since_dt = now_dt - timedelta(seconds=3600)
    if since_dt > now_dt:
        since_dt = now_dt
    page_limit = max(1, min(MAX_PAGE, int(limit or DEFAULT_PAGE)))
    since_iso, now_iso = _iso(since_dt), _iso(now_dt)
    hint = max(60, page_limit * 4)
    news = [
        it
        for it in _news_items_at(observer, now_dt, limit=hint)
        if str(it.get("known_at") or "") > since_iso
    ]
    facts = [
        it
        for it in _fact_publication_items(cutoff=now_dt, limit=hint)
        if str(it.get("disclosed_at") or "") > since_iso
    ]
    companies = [
        it
        for it in _company_items(cutoff=now_dt, limit=hint)
        if str(it.get("disclosed_at") or "") > since_iso
    ]
    scope = f"offline:{since_iso}"
    page = _page([*news, *facts, *companies], limit=page_limit, cursor=cursor, scope=scope)
    changes = page["items"]
    # Group the page by topic for a readable deterministic narrative.
    topics: list[dict[str, Any]] = []
    for it in changes:
        key = (
            f"news:{it.get('source_group')}"
            if it.get("kind") == "news"
            else f"{it.get('kind')}:{it.get('fact_key') or (it.get('source') or {}).get('id') or it.get('item_id')}"
        )
        existing = next((t for t in topics if t["topic_key"] == key), None)
        if existing is None:
            topics.append(
                {
                    "topic_key": key,
                    "at": it.get("ts"),
                    "kind": it.get("kind"),
                    "title": it.get("title") or "",
                    "text": _short(it.get("text") or it.get("title"), 100),
                    "item_id": it.get("item_id"),
                }
            )
    symbols: set[str] = set()
    for it in changes:
        symbols.update(it.get("symbols") or [])
    obligations = observer_history.list_obligations(
        observer, now=now_dt, limit=obligations_limit
    )
    urgent = [o for o in obligations if o.get("overdue") or o.get("due_soon")][:3]
    state = build_current_state(
        now=now_dt, symbols=sorted(symbols) or None, limit=state_limit
    )
    open_orders = hist_db.observer_open_orders(observer, limit=20)
    positions = hist_db.observer_positions(observer)

    parts: list[str] = [f"你离开期间（{since_iso} → {now_iso}）："]
    if topics:
        parts.append(f"共 {len(topics)} 项变化，例如" + "；".join(
            f"「{_short(t['text'], 44)}」" for t in topics[:3]
        ) + "。")
    else:
        parts.append("没有新的相关变化。")
    if obligations:
        parts.append("仍要处理：" + "；".join(
            f"{str(o.get('text') or '')}" for o in obligations[:3]
        ) + "。")
    else:
        parts.append("没有已知的未结束义务。")
    if state.get("items"):
        parts.append("仍有效的公开状态：" + str(state.get("text") or "") + "。")
    if urgent:
        parts.append("眼前最急：" + str(urgent[0].get("text") or "") + "。")
    else:
        parts.append("眼前没有临近截止的事务。")
    text = "".join(parts)
    return {
        "observer": observer,
        "as_of": now_iso,
        "since": since_iso,
        "changes": changes,
        "topics": topics,
        "next_cursor": page["next_cursor"],
        "has_more": page["has_more"],
        "returned": page["returned"],
        "still_open": {
            "obligations": obligations,
            "current_state": state,
            "open_orders": open_orders,
            "positions": positions,
        },
        "urgent": urgent,
        "text": text,
        "no_llm": True,
        "visibility": "OBSERVER",
    }


__all__ = [
    "build_public_chronicle",
    "build_personal_review",
    "build_offline_summary",
]
