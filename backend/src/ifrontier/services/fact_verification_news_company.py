"""News publication and company registration facts.

News publication requires a public ``news.broadcasted`` event for the exact
variant (private delivery is not public evidence); company registration
separates internal registration truth from approved public disclosures and
their news publication.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence

from ifrontier.services import evidence_sources as ev
from ifrontier.services.evidence_sources import (
    FactQueryError,
    SourceUnavailable,
    build_result,
    denied_result,
    make_coverage,
    make_provenance,
)
from ifrontier.services.fact_verification_core import (
    _CS,
    _CNO,
    _CNF,
    _INSUF,
    _UNAVAIL,
    _NYD,
    _time_args,
    _clean,
    _missing_source,
    _identity_in,
)

# ---------------------------------------------------------------------------
# News publication
# ---------------------------------------------------------------------------


def _variant_relation(variant: Mapping[str, Any], root_variant_id: str | None) -> str:
    parent = str(variant.get("parent_variant_id") or "").strip()
    vid = str(variant.get("variant_id") or "")
    if not parent:
        return "original" if (root_variant_id is None or vid == root_variant_id) else "alternate"
    try:
        rows = ev.fetchall(
            "SELECT 1 AS ok FROM events WHERE event_type IN "
            "('news.variant_mutated', 'EventType.NEWS_VARIANT_MUTATED') "
            "AND json_extract(payload_json, '$.new_variant_id') = ? LIMIT 1",
            (vid,),
        )
        if rows:
            return "correction"
    except SourceUnavailable:
        pass
    return "retelling"


def verify_news_publication(
    observer: object, *, variant_id: str | None = None, card_id: str | None = None,
    period: Mapping[str, Any] | None = None, as_of: Any = None,
) -> dict[str, Any]:
    """Whether a news message/variant was publicly broadcast by ``as_of``.

    Public entitlement is the presence of a ``news.broadcasted`` event for the
    exact variant; ``news.delivered`` / private inbox delivery is not public.
    All variants/broadcasts of one original card count as one logical source
    (never deduplicated by text); corrections/retellings retain parent links.
    """
    vid = str(variant_id or "").strip() or None
    cid_in = str(card_id or "").strip() or None
    if vid is None and cid_in is None:
        raise FactQueryError("variant_id or card_id is required")
    as_of_dt, period_obj = _time_args(period, as_of)
    target = {"variant_id": vid, "card_id": cid_in}
    try:
        variant_row = ev.news_variant(vid) if vid else None
        card_id = str(variant_row.get("card_id") or "") if variant_row else cid_in
        card_row = ev.news_card(card_id) if card_id else None
        if variant_row is None and card_row is None:
            return denied_result(
                fact_type=ev.FACT_NEWS_PUBLICATION, observer=observer, target=target,
                period=period_obj, as_of=as_of_dt,
            )
        variants, truncated = ev.news_variants(card_id, limit=ev.MAX_NEWS_VARIANTS)
        if variant_row is None and vid:
            variants = [v for v in variants if str(v.get("variant_id") or "") == vid]
        elif variant_row is not None:
            # include ancestors and siblings for version/correction provenance
            pass
    except SourceUnavailable as exc:
        return _missing_source(
            fact_type=ev.FACT_NEWS_PUBLICATION, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt, exc=exc, scope="news_feed",
        )
    variants = [v for v in variants if v.get("variant_id")]
    variants_by_id = {str(v["variant_id"]): v for v in variants}
    if variant_row is not None and str(variant_row.get("variant_id") or "") not in variants_by_id:
        variants.append(variant_row)
        variants_by_id[str(variant_row["variant_id"])] = variant_row
    # Ensure correction/ancestor chain is represented (bounded).
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    cursor = variant_row
    while cursor is not None and str(cursor.get("variant_id") or "") not in seen and len(seen) < 50:
        cvid = str(cursor["variant_id"])
        seen.add(cvid)
        chain.append(cursor)
        parent = str(cursor.get("parent_variant_id") or "").strip()
        if not parent:
            break
        try:
            cursor = ev.news_variant(parent)
        except SourceUnavailable:
            cursor = None
    for item in chain:
        item_vid = str(item["variant_id"])
        if item_vid not in variants_by_id:
            variants.append(item)
            variants_by_id[item_vid] = item
    variants.sort(key=lambda v: str(v.get("published_at") or v.get("created_at") or ""))
    root_id = str(variants[0]["variant_id"]) if variants else None
    target_vids = [vid] if vid else [str(v["variant_id"]) for v in variants]
    all_public: dict[str, list[dict[str, Any]]] = {}
    for v in variants:
        v_id = str(v["variant_id"])
        try:
            b = ev.broadcasts_for_variant(v_id, as_of=as_of_dt)
        except SourceUnavailable as exc:
            return _missing_source(
                fact_type=ev.FACT_NEWS_PUBLICATION, observer=observer, target=target,
                period=period_obj, as_of=as_of_dt, exc=exc, scope="news_feed",
            )
        if b:
            all_public[v_id] = b
    public_variant_ids = set(all_public)
    target_public = any(v in public_variant_ids for v in target_vids)

    # Private access: recipient of a delivery, author/publisher, or owner.
    variants_for_access = target_vids if vid else list(variants_by_id)
    obs_variants = sorted(ev.identity_variants(observer) or {""})
    try:
        deliveries = ev.deliveries_for_variants(variants_for_access, obs_variants, limit=ev.MAX_DELIVERY_ROWS) if not ev.is_public_observer(observer) else []
    except SourceUnavailable:
        deliveries = []
    own_delivery_times: dict[str, datetime] = {}
    delivery_details: list[dict[str, Any]] = []
    for d in deliveries:
        if str(d.get("delivery_reason") or "").upper() == "BROADCAST":
            # Broadcast deliveries are public distribution receipts, not private access.
            continue
        delivered_at = ev.parse_iso(d.get("delivered_at"))
        try:
            de = ev.delivery_event_for_delivery(str(d.get("delivery_id") or ""))
            if de is not None:
                delivered_at = ev.parse_iso(de.get("occurred_at")) or delivered_at
        except SourceUnavailable:
            pass
        if delivered_at is not None and delivered_at > as_of_dt:
            continue
        v_id = str(d.get("variant_id") or "")
        if delivered_at is not None and (v_id not in own_delivery_times or delivered_at < own_delivery_times[v_id]):
            own_delivery_times[v_id] = delivered_at
        delivery_details.append({
            "variant_id": v_id, "delivered_at": ev.iso(delivered_at),
            "from_actor_id": str(d.get("from_actor_id") or ""),
            "delivery_reason": str(d.get("delivery_reason") or ""),
            "visibility_level": str(d.get("visibility_level") or ""),
        })
    public_observer = ev.is_public_observer(observer)
    publisher_access = bool(card_row and _identity_in(observer, [card_row.get("publisher_id")]))
    authored_vids = {
        str(v.get("variant_id") or "") for v in variants
        if _identity_in(observer, [v.get("author_id")])
    }
    try:
        owner = bool(card_id and ev.news_owner(card_id, observer)) if not public_observer else False
    except SourceUnavailable:
        owner = False
    if public_observer:
        # "public"/anonymous is not an author, owner or private recipient.
        publisher_access, authored_vids, owner = False, set(), False
    private_access = publisher_access or owner or bool(own_delivery_times) or bool(authored_vids)

    def visible_variant(v: Mapping[str, Any]) -> bool:
        v_id = str(v["variant_id"])
        return v_id in public_variant_ids or v_id in own_delivery_times or v_id in authored_vids or publisher_access or owner

    if vid is not None:
        target_private_access = bool(
            vid in public_variant_ids or vid in own_delivery_times or vid in authored_vids or publisher_access or owner
        )
    else:
        target_private_access = private_access

    # Determine broadcasts in the requested occurrence window for target variant(s).
    in_period_broadcasts: list[dict[str, Any]] = []
    any_broadcast: list[dict[str, Any]] = []
    for v_id, events in all_public.items():
        if v_id not in target_vids:
            continue
        for e in events:
            t = ev.parse_iso(e.get("occurred_at"))
            if t is None or t > as_of_dt:
                continue
            any_broadcast.append(e)
            if period_obj.includes(t):
                in_period_broadcasts.append(e)

    if not target_public and not target_private_access:
        return denied_result(
            fact_type=ev.FACT_NEWS_PUBLICATION, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt,
        )

    # Build one provenance record per original card (never per retelling/text).
    versions: list[dict[str, Any]] = []
    channels: set[str] = set()
    for v in variants:
        v_id = str(v["variant_id"])
        if not visible_variant(v):
            continue
        rel = _variant_relation(v, root_id)
        broadcasts = []
        for e in all_public.get(v_id, []):
            t = ev.parse_iso(e.get("occurred_at"))
            if t is None or t > as_of_dt:
                continue
            p = e.get("payload", {})
            channels.add(str(p.get("channel") or ""))
            broadcasts.append({
                "channel": str(p.get("channel") or ""),
                "broadcasted_at": ev.iso(t),
                "broadcast_event_id": str(e.get("event_id") or ""),
                "delivered_count": int(p.get("delivered_count") or 0),
            })
        version_view: dict[str, Any] = {
            "variant_id": v_id, "parent_variant_id": str(v.get("parent_variant_id") or "") or None,
            "relation": rel, "published_at": str(v.get("published_at") or v.get("created_at") or "") or None,
            "author_id": str(v.get("author_id") or ""), "mutation_depth": int(v.get("mutation_depth") or 0),
            "public_broadcasts": broadcasts,
            "target": v_id in target_vids,
        }
        if v_id in own_delivery_times:
            version_view["private_delivery"] = {
                "delivered_at": ev.iso(own_delivery_times[v_id]),
                "deliveries": [d for d in delivery_details if d["variant_id"] == v_id],
            }
        versions.append(version_view)

    first_time = None
    for v in variants:
        t = ev.parse_iso(v.get("published_at") or v.get("created_at"))
        if t is not None and (first_time is None or t < first_time):
            first_time = t
    acquired = None
    for v_id in target_vids:
        for e in all_public.get(v_id, []):
            t = ev.parse_iso(e.get("occurred_at"))
            if t is not None and t <= as_of_dt and (acquired is None or t < acquired):
                acquired = t
        if acquired is None and v_id in own_delivery_times:
            acquired = own_delivery_times[v_id]
    disclosed = acquired if target_public else None
    provenance = []
    if versions:
        provenance.append(make_provenance(
            source_type="news_original", source_id=card_id,
            source_identity={"card_id": card_id, "root_variant_id": root_id},
            occurred_at=first_time, observed_at=first_time, acquired_at=acquired, disclosed_at=disclosed,
            visibility="public" if target_public else "private",
            authorization_scope="public" if target_public else "private_recipient_or_author",
            version=None, relation="original",
            details={
                "dedupe_key": "card_id", "source_count": 1,
                "channels": sorted(c for c in channels if c),
                "versions": versions, "target_variants": target_vids,
                "public_broadcast_in_period": bool(in_period_broadcasts),
            },
        ))
    detail = {
        "card_id": card_id or None, "target_variant_ids": target_vids,
        "public": bool(target_public),
        "publicly_visible_now": bool(target_public and card_row is not None and not int(card_row.get("is_suppressed") or 0)),
        "suppressed": bool(card_row is not None and int(card_row.get("is_suppressed") or 0)),
        "in_period_broadcast": bool(in_period_broadcasts),
        "broadcast_outside_period": bool(any_broadcast and not in_period_broadcasts),
        "versions": versions,
        "private_delivery_to_observer": bool(own_delivery_times) if not ev.is_public_observer(observer) else False,
        "deliveries_to_observer": delivery_details if not ev.is_public_observer(observer) else [],
        "redacted": not target_public,
    }
    gaps = ["news_records_are_limited_and_private_messages_are_not_public_evidence"]
    if truncated:
        gaps.append("news_variants_truncated")
    if card_row is not None and int(card_row.get("is_suppressed") or 0):
        gaps.append("card_suppressed_from_public_feed")
    coverage_sources = [
        {"name": "news", "kind": "cards_and_variants", "complete": not truncated},
        {"name": "news.broadcasted events", "kind": "public_event_log", "complete": True},
    ]
    if in_period_broadcasts:
        status, reason_code = _CS, None
        occurred = claim_true = True
        unknowns: list[str] = []
        summary = "The message/version was publicly broadcast within the covered window."
        coverage = make_coverage(
            scope="public_news_feed", complete=not truncated, period=period_obj,
            sources=coverage_sources, gaps=gaps if truncated else [],
            notes=["publication requires a broadcast event for the exact variant; private delivery alone is not public"],
            authorization_scope="public",
        )
    elif period_obj.not_due and (target_private_access or target_public):
        status, reason_code = _NYD, "period_not_elapsed"
        occurred = claim_true = None
        unknowns = ["the requested period has not fully elapsed by as_of"]
        summary = "The requested period is not yet due; no public broadcast of this message was observed so far."
        coverage = make_coverage(
            scope="public_news_feed", complete=False, period=period_obj,
            sources=coverage_sources, gaps=["period_not_elapsed", *gaps],
            authorization_scope="public" if target_public else "private_recipient_or_author", redacted=not target_public,
        )
    else:
        status, reason_code = _CNF, "no_public_broadcast_observed"
        occurred = claim_true = None
        unknowns = ["limited news records cannot prove an absolute non-occurrence; private delivery is not public"]
        summary = "No public broadcast of the requested message/version was observed within the covered window."
        coverage = make_coverage(
            scope="public_news_feed", complete=False, period=period_obj,
            sources=coverage_sources, gaps=gaps,
            notes=["news records are not a complete world record; only broadcast events establish public status"],
            authorization_scope="public" if target_public else "private_recipient_or_author", redacted=not target_public,
        )
    return build_result(
        fact_type=ev.FACT_NEWS_PUBLICATION, observer=observer, target=target,
        period=period_obj, as_of=as_of_dt, status=status, detail=_clean(detail),
        provenance=provenance, coverage=coverage, unknowns=unknowns, summary=summary,
        occurred=occurred, claim_true=claim_true, reason_code=reason_code,
    )


# ---------------------------------------------------------------------------
# Company formal registration vs disclosure vs news
# ---------------------------------------------------------------------------


def _company_internal_allowed(observer: object, symbol: str) -> bool:
    return (
        ev.is_internal_observer(observer)
        or ev.identities_match(observer, f"issuer:{symbol}")
        or ev.identities_match(observer, f"company:{symbol}")
    )


def _public_disclosures(symbol: str, as_of: datetime) -> tuple[list[dict[str, Any]], list[str]]:
    gaps: list[str] = []
    rows = ev.company_disclosure_rows(symbol)
    projections: list[dict[str, Any]] = []
    for row in rows:
        disclosed = ev.parse_iso(row.get("disclosed_at"))
        occurred = ev.parse_iso(row.get("occurred_at"))
        if disclosed is None or occurred is None:
            gaps.append("disclosure_time_invalid")
            continue
        if disclosed > as_of or occurred > as_of:
            continue
        pub = ev.disclosure_publication_state(str(row.get("disclosure_id") or ""))
        projections.append({
            "disclosure_id": str(row.get("disclosure_id") or ""),
            "symbol": str(row.get("symbol") or ""),
            "state": str(row.get("state") or ""),
            "reason": str(row.get("reason") or ""),
            "occurred_at": str(row.get("occurred_at") or ""),
            "disclosed_at": str(row.get("disclosed_at") or ""),
            "published_in_news": bool(pub["broadcast"]),
            "news_broadcasted_at": ev.iso(pub["broadcast_at"]) if pub["broadcast_at"] else None,
            "news_card_id": pub.get("card_id") if pub["broadcast"] else None,
            "news_variant_id": pub.get("variant_id") if pub["broadcast"] else None,
            "_occurred_dt": occurred,
            "_disclosed_dt": disclosed,
        })
    projections.sort(key=lambda p: (p["_occurred_dt"], p["_disclosed_dt"], p["disclosure_id"]))
    return projections, gaps


def _strip_company_private(projection: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in projection.items() if not k.startswith("_")}


def _disclosed_changes(public_rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    prev_state = None
    for row in public_rows:
        state = str(row["state"])
        if prev_state is not None and state != prev_state:
            changes.append({
                "from_state": prev_state, "to_state": state,
                "occurred_at": row["occurred_at"], "disclosed_at": row["disclosed_at"],
                "disclosure_id": row["disclosure_id"],
                "published_in_news": row["published_in_news"],
            })
        prev_state = state
    return changes


def verify_company_registration(
    observer: object, *, symbol: str, claim: str = "state_changed", basis: str = "auto",
    period: Mapping[str, Any] | None = None, as_of: Any = None,
) -> dict[str, Any]:
    """Whether a company's formal registration state changed.

    ``basis="internal"`` reads the append-only ``company_history`` registration
    record (trusted system/issuer only) and also reports approved public
    disclosures and whether they were broadcast as news.  ``basis="public"``
    (default for players) only reads approved disclosures whose ``disclosed_at``
    is entitled by ``as_of`` and never claims an absolute negative for internal
    registration.  ``basis="auto"`` picks internal for trusted internal/issuer
    observers and public otherwise.
    """
    sym = str(symbol or "").strip().upper()
    if not sym:
        raise FactQueryError("symbol is required")
    claim = str(claim or "state_changed").strip().lower()
    if claim != "state_changed":
        raise FactQueryError("company_registration only supports claim='state_changed'")
    basis = str(basis or "auto").strip().lower()
    if basis not in {"auto", "internal", "public"}:
        raise FactQueryError("basis must be auto, internal or public")
    as_of_dt, period_obj = _time_args(period, as_of)
    internal_allowed = _company_internal_allowed(observer, sym)
    use_internal = internal_allowed if basis == "auto" else (basis == "internal" and internal_allowed)
    requested_basis = "internal" if (basis == "internal" or (basis == "auto" and internal_allowed) or use_internal) else "public"
    target = {"symbol": sym, "claim": claim, "basis": requested_basis}
    if basis == "internal" and not internal_allowed:
        return denied_result(
            fact_type=ev.FACT_COMPANY_REGISTRATION, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt,
        )
    try:
        public_rows_raw, public_gaps = _public_disclosures(sym, as_of_dt)
    except SourceUnavailable as exc:
        if not use_internal:
            return _missing_source(
                fact_type=ev.FACT_COMPANY_REGISTRATION, observer=observer, target=target,
                period=period_obj, as_of=as_of_dt, exc=exc, scope="company_disclosures",
            )
        public_rows_raw, public_gaps = [], ["company_disclosures_unavailable"]
    public_rows = [_strip_company_private(p) for p in public_rows_raw]
    disclosed_changes = _disclosed_changes(public_rows_raw)
    provenance: list[dict[str, Any]] = []
    for p in public_rows_raw:
        provenance.append(make_provenance(
            source_type="company_disclosure", source_id=p["disclosure_id"],
            source_identity={"disclosure_id": p["disclosure_id"], "symbol": sym},
            occurred_at=p["_occurred_dt"], observed_at=p["_disclosed_dt"], acquired_at=p["_disclosed_dt"],
            disclosed_at=p["_disclosed_dt"], visibility="public", authorization_scope="public",
            relation="original",
            details={
                "state": p["state"], "reason": p["reason"],
                "published_in_news": p["published_in_news"],
                "news_broadcasted_at": p["news_broadcasted_at"],
                "news_card_id": p["news_card_id"], "news_variant_id": p["news_variant_id"],
            },
        ))
    if not use_internal:
        public_changes_in_period = [c for c in disclosed_changes if period_obj.includes(ev.parse_iso(c["occurred_at"]))]
        coverage = make_coverage(
            scope="company_public_disclosures", complete=False, period=period_obj,
            sources=[{"name": "company_disclosures", "kind": "approved_public_projection", "complete": False},
                     {"name": "news.broadcasted", "kind": "public_event_log", "complete": True}],
            gaps=["internal_registration_not_publicly_observable", "public_disclosures_are_approved_subsets", *public_gaps],
            notes=["approved public disclosures and news broadcasts are reported separately; internal registration truth requires basis='internal'"],
            authorization_scope="public",
        )
        detail = {
            "symbol": sym, "claim": claim, "basis": "public_disclosure",
            "registration_withheld": True,
            "disclosed_changes": disclosed_changes,
            "disclosures": public_rows,
            "internal_registration_observable": False,
        }
        if public_changes_in_period:
            status, reason_code = _CS, None
            occurred = claim_true = True
            unknowns: list[str] = []
            summary = "Public disclosures show a company registration state change within the covered window."
            coverage["complete"] = True
            coverage["gaps"] = [g for g in coverage["gaps"] if g == "internal_registration_not_publicly_observable"]
        elif period_obj.not_due:
            status, reason_code = _NYD, "period_not_elapsed"
            occurred = claim_true = None
            unknowns = ["the requested period has not fully elapsed by as_of"]
            summary = "The requested period is not yet due; no disclosed state change was observed so far."
        else:
            status, reason_code = _CNF, "no_disclosed_state_change_observed"
            occurred = claim_true = None
            unknowns = ["internal registration may have changed without an approved public disclosure"]
            summary = "No approved public disclosure shows a registration state change in the covered window; internal truth is not observable."
        return build_result(
            fact_type=ev.FACT_COMPANY_REGISTRATION, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt, status=status, detail=_clean(detail),
            provenance=provenance, coverage=coverage, unknowns=unknowns, summary=summary,
            occurred=occurred, claim_true=claim_true, reason_code=reason_code,
        )

    # Internal registration basis: trusted system / issuer self.
    try:
        history_rows = ev.company_history(sym)
    except SourceUnavailable as exc:
        return _missing_source(
            fact_type=ev.FACT_COMPANY_REGISTRATION, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt, exc=exc, scope="company_registry",
        )
    if not history_rows:
        return build_result(
            fact_type=ev.FACT_COMPANY_REGISTRATION, observer=observer, target=target,
            period=period_obj, as_of=as_of_dt, status=_UNAVAIL, reason_code="company_not_registered",
            detail={"symbol": sym, "claim": claim, "basis": "internal_registration"},
            provenance=[], coverage=make_coverage(scope="company_registry", complete=False, period=period_obj, gaps=["company_not_registered"], authorization_scope="internal_system"),
            unknowns=["no formal registration record exists for this symbol"],
            summary="Company registration record is unavailable.",
        )
    history = sorted(history_rows, key=lambda r: int(r.get("seq") or 0))
    prev_state = None
    changes: list[dict[str, Any]] = []
    invalid_time = False
    for row in history:
        state = str(row.get("state") or "")
        event_id = str(row.get("event_id") or "")
        is_listing = event_id.startswith("listing:")
        if is_listing:
            prev_state = state
            continue
        t = ev.parse_iso(row.get("occurred_at"))
        if t is None:
            invalid_time = True
            continue
        if prev_state is not None and state != prev_state:
            changes.append({
                "event_id": event_id, "from_state": prev_state, "to_state": state,
                "state": state, "occurred_at": ev.iso(t), "reason": str(row.get("reason") or ""),
                "_occurred_dt": t,
            })
        prev_state = state
    changes.sort(key=lambda c: c["_occurred_dt"])
    for c in changes:
        if period_obj.includes(c["_occurred_dt"]) and period_obj.includes(c["_occurred_dt"]) and c["_occurred_dt"] <= as_of_dt:
            provenance.append(make_provenance(
                source_type="company_registration", source_id=c["event_id"],
                source_identity={"symbol": sym, "event_id": c["event_id"]},
                occurred_at=c["_occurred_dt"], observed_at=c["_occurred_dt"], acquired_at=c["_occurred_dt"],
                visibility="internal", authorization_scope="internal_system",
                details={"from_state": c["from_state"], "to_state": c["to_state"], "reason": c["reason"]},
            ))
    in_period = [c for c in changes if period_obj.includes(c["_occurred_dt"])]
    detail = {
        "symbol": sym, "claim": claim, "basis": "internal_registration",
        "registration_changed": bool(in_period),
        "registration_changes": [{k: v for k, v in c.items() if not k.startswith("_")} for c in in_period],
        "all_registration_changes_count": len(changes),
        "public_disclosures": public_rows,
        "disclosed_changes": disclosed_changes,
        "public_news_published_count": sum(1 for p in public_rows if p["published_in_news"]),
        "internal_registration_observable": True,
    }
    gaps = list(public_gaps)
    if invalid_time:
        gaps.append("registration_time_invalid")
    sources = [
        {"name": "company_history", "kind": "registration_registry", "complete": not invalid_time},
        {"name": "company_disclosures", "kind": "approved_public_projection", "complete": False},
    ]
    if in_period:
        status, reason_code = _CS, None
        occurred = claim_true = True
        unknowns: list[str] = []
        summary = "The formal company registration state changed within the covered window."
        coverage = make_coverage(
            scope="company_registry", complete=not invalid_time, period=period_obj,
            sources=sources, gaps=gaps,
            notes=["registration changes come from company_history; approved disclosures and news publication are reported separately"],
            authorization_scope="internal_system",
        )
    elif period_obj.not_due:
        status, reason_code = _NYD, "period_not_elapsed"
        occurred = claim_true = None
        unknowns = ["the requested period has not fully elapsed by as_of"]
        summary = "The requested period is not yet due; no registration state change was observed so far."
        coverage = make_coverage(scope="company_registry", complete=False, period=period_obj, sources=sources, gaps=["period_not_elapsed", *gaps], authorization_scope="internal_system")
    elif invalid_time:
        status, reason_code = _INSUF, "registration_time_invalid"
        occurred = claim_true = None
        unknowns = ["some registration rows have invalid occurrence times"]
        summary = "Registration history contains invalid timestamps; negative coverage is not complete."
        coverage = make_coverage(scope="company_registry", complete=False, period=period_obj, sources=sources, gaps=gaps, authorization_scope="internal_system")
    else:
        status, reason_code = _CNO, None
        occurred = claim_true = False
        unknowns = []
        summary = "The formal company registration state did not change within the fully covered registry window."
        coverage = make_coverage(
            scope="company_registry", complete=True, period=period_obj,
            sources=sources, notes=["company_history is append-only; initial listing baseline is not a state change; late facts never replace newer state"],
            authorization_scope="internal_system",
        )
    return build_result(
        fact_type=ev.FACT_COMPANY_REGISTRATION, observer=observer, target=target,
        period=period_obj, as_of=as_of_dt, status=status, detail=_clean(detail),
        provenance=provenance, coverage=coverage, unknowns=unknowns, summary=summary,
        occurred=occurred, claim_true=claim_true, reason_code=reason_code,
    )
