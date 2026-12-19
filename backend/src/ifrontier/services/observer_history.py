"""Observer-scoped recent changes grouped by source (conflict kept together).

The per-observer change selection lives here; personal experiences,
obligations and old-memory candidates live in :mod:`observer_personal` and are
re-exported below so existing callers can keep importing ``observer_history``.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

from ifrontier.infra.sqlite import news_history as hist_db
from ifrontier.services import news_lifecycle as lifecycle
from ifrontier.services.observer_personal import (
    _CONTRACT_EVENT_LABELS,
    DIRECTION_DOWN,
    DIRECTION_NEUTRAL,
    DIRECTION_UNKNOWN,
    DIRECTION_UP,
    _dt,
    _direction_for,
    _iso,
    _now,
    _opposes,
    _short,
    build_memory_candidates,
    list_obligations,
    list_personal_experiences,
)

# ---------------------------------------------------------------------------
# Relevant recent changes for one observer (used by AI context and /changes)
# ---------------------------------------------------------------------------


def _sample_group_materials(
    observer: str,
    group: Mapping[str, Any],
    *,
    start: datetime,
    end: datetime,
    now: datetime,
    extra_known: Mapping[str, datetime | None] | None = None,
    newest_limit: int = 8,
    rows: list[dict[str, Any]] | None = None,
    prior_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    card_id = str(group["card_id"])
    if rows is None:
        rows = hist_db.observer_window_variants(
            observer,
            start=_iso(start) or "",
            end=_iso(end) or "",
            card_id=card_id,
            newest_limit=newest_limit,
            oldest_limit=1,
        )
    if prior_rows is None:
        # Earlier versions of the same source the observer already had are kept
        # for conflict detection (e.g. an older opposite statement next to a new
        # correction), but they are never counted as new arrivals.
        prior_rows = hist_db.observer_card_known_variants(
            observer, end=_iso(end) or "", card_id=card_id, limit=6
        )
    known: dict[str, datetime | None] = {}
    for row in [*prior_rows, *rows]:
        known[str(row["variant_id"])] = _dt(row.get("known_at"))
    for vid, known_dt in (extra_known or {}).items():
        known.setdefault(str(vid), known_dt)
    variant_ids = list(known)
    if not variant_ids:
        return []
    safe_rows = {row["variant_id"]: row for row in hist_db.safe_variant_rows(variant_ids)}
    materials: list[dict[str, Any]] = []
    for vid in variant_ids:
        safe = safe_rows.get(vid)
        if safe is None:
            continue
        info = _direction_for(vid, safe, now=now)
        materials.append(
            {
                "variant_id": vid,
                "card_id": card_id,
                "source_group": info["source_group"] or card_id,
                "text": safe["text"],
                "author_id": safe["author_id"],
                "symbols": list(safe.get("symbols") or []),
                "kind": safe["kind"],
                "mutation_depth": int(safe.get("mutation_depth") or 0),
                "parent_variant_id": safe.get("parent_variant_id"),
                "published_at": safe.get("published_at") or "",
                "direction": info["direction"],
                "polarity": info["polarity"],
                "direction_map": info["direction_map"],
                "visible_claim": info["visible_claim"],
                "claim": info["claim"],
                "claim_text": info["claim_text"],
                "claim_panel": info["claim_panel"],
                "is_correction": bool(
                    safe.get("parent_variant_id")
                    or info["claim_text_conflict"]
                ),
                "known_at": known.get(vid),
            }
        )
    return materials


# ---------------------------------------------------------------------------
# Current relevant changes (groups with both sides of same-source conflicts)
# ---------------------------------------------------------------------------


def build_change_groups(
    observer: str,
    *,
    now: datetime | str | None = None,
    since: datetime | str | None = None,
    lookback_seconds: int | None = None,
    symbols: Iterable[str] | None = None,
    positions: Mapping[str, float] | None = None,
    open_orders: Iterable[Any] | None = None,
    trigger_variant_id: str | None = None,
    pending_variant_ids: Iterable[str] | None = None,
    max_groups: int = 2,
    max_materials_per_group: int = 8,
) -> dict[str, Any]:
    """Select up to ``max_groups`` relevant source groups for one observer.

    Bounded by construction: receipts/deliveries/broadcasts in the lookback
    window are aggregated per source group in SQL, only the top candidates are
    sampled for direction/conflict, and only selected groups are expanded into
    full reader-visible materials.  Ten thousand reposts of one source occupy a
    single group slot and never crowd out a counter-evidence group or the
    trigger group.
    """
    now_dt = _now(now)
    cfg = lifecycle.load_lifecycle_config()
    lookback = int(
        lookback_seconds if lookback_seconds is not None else cfg.change_lookback_seconds
    )
    end = now_dt
    since_dt = _dt(since)
    if since_dt is not None:
        start = since_dt
    else:
        start = now_dt - timedelta(seconds=max(0, lookback))
    if start > end:
        start = end
    start_iso, end_iso = _iso(start), _iso(end)
    stats: dict[str, Any] = {"source_groups_considered": 0, "materials_loaded": 0, "queries": 0}

    extra_ids: list[str] = []
    for vid in [trigger_variant_id, *(pending_variant_ids or [])]:
        if vid and str(vid) not in extra_ids:
            extra_ids.append(str(vid))
    extra_ids = extra_ids[:40]

    positions_map = (
        {str(k).upper(): float(v) for k, v in positions.items()}
        if positions is not None
        else hist_db.observer_positions(observer)
    )
    if open_orders is not None:
        order_symbols = {
            str(o.get("symbol") or "").upper()
            for o in open_orders
            if isinstance(o, Mapping) and o.get("symbol")
        }
    else:
        try:
            order_symbols = {
                str(o.get("symbol") or "").upper()
                for o in hist_db.observer_open_orders(observer, limit=50)
            }
        except Exception:
            order_symbols = set()
    requested_symbols = {str(s).upper() for s in (symbols or []) if str(s or "").strip()}
    focus_symbols = set(requested_symbols) | set(positions_map) | order_symbols

    # One bounded snapshot of the observer's newest first-known versions per
    # room call (a single indexed pass over own receipts/deliveries/broadcasts)
    # instead of scanning per source group or per history item.
    known_rows = hist_db.observer_card_known_variants(
        observer,
        end=end_iso or "",
        card_id=None,
        limit=max(120, int(max_groups) * 30),
    )
    group_map: dict[str, dict[str, Any]] = {}
    new_rows_by_card: dict[str, list[dict[str, Any]]] = {}
    prior_rows_by_card: dict[str, list[dict[str, Any]]] = {}
    for row in known_rows:
        card = str(row.get("card_id") or "")
        known_at = _dt(row.get("known_at"))
        if not card or known_at is None or known_at > now_dt:
            continue
        if known_at >= start:
            new_rows_by_card.setdefault(card, []).append(row)
            entry = group_map.setdefault(
                card,
                {
                    "card_id": card,
                    "variant_count": 0,
                    "first_at": _iso(known_at),
                    "last_at": _iso(known_at),
                    "mentions": 0,
                },
            )
            entry["variant_count"] = int(entry["variant_count"]) + 1
            if str(entry.get("last_at") or "") < str(_iso(known_at) or ""):
                entry["last_at"] = _iso(known_at)
            if not entry.get("first_at") or str(_iso(known_at)) < str(entry["first_at"]):
                entry["first_at"] = _iso(known_at)
        else:
            prior_rows_by_card.setdefault(card, []).append(row)
    stats["source_groups_considered"] = len(group_map)

    # Extra variants (trigger / pending) may predate the bounded snapshot (an
    # old duplicate trigger or a pending task from before the window).
    pending_set = {str(v) for v in (pending_variant_ids or []) if str(v or "").strip()}
    trigger_is_new = False
    extra_meta: dict[str, dict[str, Any]] = {}
    if extra_ids:
        safe_extra = {r["variant_id"]: r for r in hist_db.safe_variant_rows(extra_ids)}
        broadcast_extra = hist_db.broadcast_times_by_variant(
            [v for v in extra_ids if v in safe_extra], end=end_iso
        )
        for vid in extra_ids:
            safe = safe_extra.get(vid)
            if safe is None:
                continue
            knowledge = lifecycle.observer_knowledge(
                observer, vid, now=now_dt, public_at=_dt(broadcast_extra.get(vid))
            )
            known_at = knowledge.get("known_at")
            if known_at is None or known_at > now_dt:
                continue
            card = safe["card_id"]
            entry = group_map.setdefault(
                card,
                {
                    "card_id": card,
                    "variant_count": 0,
                    "first_at": _iso(known_at),
                    "last_at": _iso(known_at),
                    "mentions": 0,
                },
            )
            entry.setdefault("extra_variants", []).append(vid)
            extra_meta[vid] = {
                "known_at": known_at,
                "time_source": knowledge.get("time_source"),
                "public_at": knowledge.get("public_at"),
                "card_id": card,
                "is_new": bool(vid in pending_set or known_at >= start),
            }
            already = {
                str(r["variant_id"])
                for r in (
                    new_rows_by_card.get(card, []) + prior_rows_by_card.get(card, [])
                )
            }
            if vid not in already:
                synthetic = {
                    "card_id": card,
                    "variant_id": vid,
                    "known_at": _iso(known_at),
                    "last_at": _iso(known_at),
                }
                if vid in pending_set or known_at >= start:
                    new_rows_by_card.setdefault(card, []).append(synthetic)
                    entry["variant_count"] = int(entry.get("variant_count") or 0) + 1
                else:
                    prior_rows_by_card.setdefault(card, []).append(synthetic)
    if trigger_variant_id:
        trigger_meta = extra_meta.get(str(trigger_variant_id))
        trigger_is_new = bool(
            trigger_meta and (str(trigger_variant_id) in pending_set or trigger_meta["known_at"] >= start)
        )

    # --- phase 1: cheap sampling per source group for ranking ----------------
    candidates: list[dict[str, Any]] = []
    for card, group in group_map.items():
        extra_for_card = list(group.get("extra_variants") or [])
        card_new_rows = new_rows_by_card.get(card)
        card_prior_rows = prior_rows_by_card.get(card)
        if not card_new_rows and not extra_for_card:
            card_new_rows = hist_db.observer_window_variants(
                observer,
                start=start_iso or "",
                end=end_iso or "",
                card_id=card,
                newest_limit=8,
                oldest_limit=1,
            )
        if card_prior_rows is None and not card_new_rows:
            card_prior_rows = hist_db.observer_card_known_variants(
                observer, end=end_iso or "", card_id=card, limit=6
            )
        sample = _sample_group_materials(
            observer,
            group,
            start=start,
            end=end,
            now=now_dt,
            extra_known={
                vid: extra_meta[vid]["known_at"]
                for vid in extra_for_card
                if vid in extra_meta
            },
            newest_limit=8,
            rows=card_new_rows,
            prior_rows=card_prior_rows or [],
        )
        if not sample:
            continue
        # Keep only material actually known by now (extras were filtered above;
        # window variants come from the observer's own receipts/deliveries or
        # public broadcasts, all <= now because end == now).
        sample_symbols: set[str] = set()
        for m in sample:
            sample_symbols.update(str(s or "").upper() for s in m.get("symbols") or [])
        sample_vids = {m["variant_id"] for m in sample}
        has_trigger = bool(trigger_variant_id and trigger_variant_id in sample_vids and trigger_is_new)
        has_pending = any(pid in sample_vids for pid in pending_set)
        new_count_sample = sum(
            1
            for m in sample
            if m["variant_id"] in pending_set
            or (m.get("known_at") is not None and m["known_at"] >= start)
        )
        if new_count_sample == 0:
            # Only already-known material for this observer: not a new change.
            continue
        pos = [m for m in sample if m["direction"] == DIRECTION_UP]
        neg = [m for m in sample if m["direction"] == DIRECTION_DOWN]
        is_conflict = bool(pos and neg) or any(m.get("claim_text_conflict") for m in sample)
        is_correction = any(m.get("is_correction") for m in sample)
        score = 0.0
        reasons: list[str] = []
        if has_trigger:
            score += 10
            reasons.append("trigger")
        if has_pending:
            score += 6
            reasons.append("pending")
        if sample_symbols & set(positions_map):
            score += 4
            reasons.append("position")
        if sample_symbols & order_symbols:
            score += 3
            reasons.append("open_order")
        if sample_symbols & requested_symbols:
            score += 2
            reasons.append("requested_symbol")
        if is_conflict:
            score += 2
            reasons.append("same_source_conflict")
        if is_correction:
            score += 1
            reasons.append("correction")
        # Recency: newer groups edge out older ones only after relevance.
        try:
            last_dt = _dt(group.get("last_at"))
            age = max(0.0, (now_dt - last_dt).total_seconds()) if last_dt else 1e9
            score += max(0.0, 1.0 - age / max(1.0, float(lookback or 1)))
        except Exception:
            pass
        candidates.append(
            {
                "card_id": card,
                "group": group,
                "sample": sample,
                "symbols": sample_symbols,
                "is_conflict": is_conflict,
                "counter_evidence": is_conflict or is_correction,
                "has_trigger": has_trigger,
                "has_pending": has_pending,
                "new_count": new_count_sample,
                "score": score,
                "reasons": reasons,
                "latest_at": max(
                    (_iso(m["known_at"]) for m in sample if m.get("known_at")),
                    default=str(group.get("last_at") or ""),
                ),
            }
        )

    # Cross-source counter-evidence: an independent source that opposes a
    # newer/other visible source on the same symbol is marked as counter-
    # evidence so repetition storms cannot push it out of the top slots.
    for cand in candidates:
        for other in candidates:
            if cand is other:
                continue
            if not (cand["symbols"] & other["symbols"]):
                continue
            opposing = any(
                _opposes(a, b)
                for a in cand["sample"]
                for b in other["sample"]
                if set(a.get("symbols") or []) & set(b.get("symbols") or [])
            )
            if opposing and str(cand["latest_at"] or "") >= str(other["latest_at"] or ""):
                if not cand["counter_evidence"]:
                    cand["reasons"].append("counter_evidence")
                cand["counter_evidence"] = True
                cand["score"] += 3
                break

    # If the caller named relevant symbols/positions/orders, restrict to
    # relevant sources (the trigger/pending groups always stay).
    if focus_symbols:
        candidates = [
            c for c in candidates
            if (c["symbols"] & focus_symbols) or c["has_trigger"] or c["has_pending"]
        ]

    candidates.sort(
        key=lambda c: (c["score"], c["latest_at"], c["card_id"]), reverse=True
    )
    selected = candidates[: max(1, int(max_groups))]
    trigger_card = next((c["card_id"] for c in candidates if c["has_trigger"]), None)
    if trigger_card and not any(c["card_id"] == trigger_card for c in selected):
        selected = [next(c for c in candidates if c["card_id"] == trigger_card)] + selected[
            : max(0, int(max_groups) - 1)
        ]

    # --- phase 2: expand selected groups into full reader-visible materials --
    groups_out: list[dict[str, Any]] = []
    for cand in selected:
        card = cand["card_id"]
        group = cand["group"]
        extra_for_card = list(group.get("extra_variants") or [])
        rows = list(new_rows_by_card.get(card) or [])
        prior_rows = list(prior_rows_by_card.get(card) or [])
        group_variant_count = int(group.get("variant_count") or 0)
        if group_variant_count > 0 and len(rows) < min(group_variant_count, max_materials_per_group + 4):
            rows = hist_db.observer_window_variants(
                observer,
                start=start_iso or "",
                end=end_iso or "",
                card_id=card,
                newest_limit=max_materials_per_group + 4,
                oldest_limit=2,
            )
        if not rows:
            prior_rows = hist_db.observer_card_known_variants(
                observer, end=end_iso or "", card_id=card, limit=6
            )
        known: dict[str, datetime | None] = {
            str(row["variant_id"]): _dt(row.get("known_at"))
            for row in [*prior_rows, *rows]
        }
        for vid in extra_for_card:
            kt = extra_meta.get(vid, {}).get("known_at")
            if kt is not None and (vid not in known or known[vid] is None or kt < known[vid]):
                known[vid] = kt
        # pending variants named by the caller which may not be in the window
        for vid in pending_variant_ids or []:
            if str(vid) in known:
                continue
            safe = hist_db.safe_variant_rows([str(vid)])
            if safe and safe[0]["card_id"] == card:
                knowledge = lifecycle.observer_knowledge(observer, str(vid), now=now_dt)
                if knowledge.get("known_at") is not None and knowledge["known_at"] <= now_dt:
                    known[str(vid)] = knowledge["known_at"]
        variant_ids = list(known)
        stats["materials_loaded"] += len(variant_ids)
        safe_map = {r["variant_id"]: r for r in hist_db.safe_variant_rows(variant_ids)}
        public_map = hist_db.broadcast_times_by_variant(variant_ids, end=end_iso)
        meta_map = hist_db.observer_material_meta(observer, variant_ids)
        materials: list[dict[str, Any]] = []
        for vid in variant_ids:
            safe = safe_map.get(vid)
            if safe is None:
                continue
            public_dt = _dt(public_map.get(vid))
            known_here = known.get(vid)
            if known_here is None:
                continue
            meta = meta_map.get(vid) or {}
            receipt_dt = _dt(meta.get("receipt_delivered_at"))
            delivery_dt = _dt(meta.get("delivery_row_delivered_at"))
            rec_dt = min(
                [d for d in (receipt_dt, delivery_dt) if d is not None], default=None
            )
            eff_dt = _dt(meta.get("receipt_effective_at"))
            lc = lifecycle.evaluate_variant_lifecycle(
                vid,
                now=now_dt,
                observer=observer,
                config=cfg,
                important=None,
                assume_visible=True,
                delivered_at=_iso(known_here),
                effective_at=_iso(eff_dt) if eff_dt is not None else None,
                first_received_at=_iso(rec_dt) if rec_dt is not None else None,
                public_at=_iso(public_dt) if public_dt is not None else None,
            )
            if lc is None:
                # Not lawfully visible (should be rare: rows came from own
                # scope).  Never include it; no existence oracle is exposed.
                continue
            # Only expose lineage the observer actually has at this instant:
            # an unreceived parent/root id (or its publication time) must not
            # leak through a child version.  Replay uses the same rule with
            # the replay cutoff, so a root received later never appears early.
            vis = lifecycle.visible_lineage(vid, observer=observer, now=now_dt)
            root_visible = bool(vis.get("root_variant_id"))
            if root_visible:
                visible_raw_dt = _dt(lc.get("raw_date"))
            else:
                visible_raw_dt = _dt(safe.get("published_at"))
            direction_info = _direction_for(vid, safe, now=now_dt)
            known_dt = _dt(lc.get("first_known_at"))
            effective_dt = _dt(lc.get("effective_at")) or known_dt
            received_via = (
                "receipt"
                if receipt_dt is not None
                else (
                    "delivery"
                    if delivery_dt is not None
                    else (
                        "broadcast"
                        if public_dt is not None
                        else str(extra_meta.get(vid, {}).get("time_source") or "author")
                    )
                )
            )
            actionable_at = max(
                [d for d in (known_dt, effective_dt) if d is not None], default=None
            )
            natural_seconds = max(0, int(cfg.natural_seconds))
            flash_seconds = max(0, int(cfg.flash_seconds))
            if visible_raw_dt is not None and known_dt is not None:
                stale_out = known_dt >= visible_raw_dt + timedelta(seconds=natural_seconds)
                is_old_out = now_dt >= visible_raw_dt + timedelta(seconds=natural_seconds)
                natural_active_out = now_dt < visible_raw_dt + timedelta(seconds=natural_seconds)
                flash_active_out = (
                    now_dt < visible_raw_dt + timedelta(seconds=flash_seconds)
                    and not bool((lc.get("flash") or {}).get("collapsed_by_read"))
                )
            else:
                stale_out = bool(lc.get("old_news"))
                is_old_out = bool(lc.get("is_old"))
                natural_active_out = bool((lc.get("natural") or {}).get("active"))
                flash_active_out = bool((lc.get("flash") or {}).get("active"))
            material = {
                "variant_id": vid,
                "card_id": safe["card_id"],
                "source_group": direction_info["source_group"] or safe["card_id"],
                "root_variant_id": vis.get("root_variant_id"),
                "visible_root_variant_id": vis.get("visible_root_variant_id"),
                "parent_variant_id": vis.get("parent_variant_id"),
                "visible_ancestors": list(vis.get("visible_chain") or []),
                "kind": safe["kind"],
                "author_id": safe["author_id"],
                "publisher_id": safe.get("publisher_id"),
                "text": safe["text"],
                "visible_claim": direction_info["visible_claim"],
                "claim": direction_info["claim"],
                "claim_text": direction_info["claim_text"],
                "claim_panel": direction_info["claim_panel"],
                "direction": direction_info["direction"],
                "direction_map": direction_info["direction_map"],
                "polarity": direction_info["polarity"],
                "claim_text_conflict": direction_info["claim_text_conflict"],
                "symbols": list(safe.get("symbols") or []),
                "published_at": safe.get("published_at") or "",
                "raw_date": _iso(visible_raw_dt),
                "delivered_at": lc.get("first_known_at"),
                "first_received_at": lc.get("first_received_at"),
                "received": bool(lc.get("first_received_at")),
                "received_via": received_via,
                "public_at": lc.get("first_public_at"),
                "effective_at": lc.get("effective_at"),
                "actionable_at": _iso(actionable_at),
                "actionable": bool(actionable_at is not None and actionable_at <= now_dt),
                "visibility": "PUBLIC" if lc.get("first_public_at") else "PRIVATE",
                "stale": bool(stale_out),
                "is_old": bool(is_old_out),
                "old_news": bool(stale_out),
                "age_seconds": (
                    round(max(0.0, (now_dt - known_dt).total_seconds()), 3)
                    if known_dt is not None
                    else None
                ),
                "raw_age_seconds": (
                    round(
                        max(
                            0.0,
                            (now_dt - _dt(lc.get("raw_date"))).total_seconds(),
                        ),
                        3,
                    )
                    if _dt(lc.get("raw_date")) is not None
                    else None
                ),
                "is_correction": bool(vis.get("is_derived")),
                "conflict": False,
                "group_id": f"src:{card}",
                "token_estimate": 0,
                "signal": {
                    "cluster_id": None,
                    "source_group": direction_info["source_group"] or safe["card_id"],
                },
                "lifecycle": {
                    "flash_active": bool(flash_active_out),
                    "natural_active": bool(natural_active_out),
                    "read_protection_active": bool(
                        (lc.get("read_protection") or {}).get("active")
                    ),
                    "archived": bool(lc.get("archived")),
                    "old_news": bool(stale_out),
                    "action_status": (lc.get("action") or {}).get("status"),
                    "missed_reasons": list(lc.get("missed_reasons") or []),
                },
                "new_for_observer": bool(
                    vid in pending_set or (known_dt is not None and known_dt >= start)
                ),
            }
            materials.append(material)

        # Conflict marking inside the group (both statements kept).
        for material in materials:
            for other in materials:
                if other is material:
                    continue
                if _opposes(material, other) and (
                    set(material.get("symbols") or []) & set(other.get("symbols") or [])
                    or not material.get("symbols")
                    or not other.get("symbols")
                ):
                    material["conflict"] = True
                    break
            if material.get("claim_text_conflict"):
                material["conflict"] = True

        # Order chronologically by first known time, then variant id.
        materials.sort(
            key=lambda m: (str(m.get("delivered_at") or ""), str(m.get("variant_id") or ""))
        )
        if len(materials) > max_materials_per_group:
            must = [m for m in materials if m.get("conflict") or m.get("is_correction")]
            keep_ids = {m["variant_id"] for m in must[:max_materials_per_group]}
            for m in materials:
                if len(keep_ids) >= max_materials_per_group:
                    break
                keep_ids.add(m["variant_id"])
            for m in reversed(materials):
                if len(keep_ids) >= max_materials_per_group:
                    break
                keep_ids.add(m["variant_id"])
            materials = [m for m in materials if m["variant_id"] in keep_ids]
        materials = materials[:max_materials_per_group]
        new_count = sum(1 for m in materials if m.get("new_for_observer"))
        if new_count == 0:
            # Only already-known material for this observer; not a new change.
            continue

        # Group heading: newest substantive statement (or the correction).
        newest = materials[-1] if materials else None
        headline = _short(newest["text"], 72) if newest else ""
        group_lines: list[str] = []
        for material in materials:
            when = str(material.get("delivered_at") or "")
            when_short = when[11:19] if len(when) >= 19 else when
            raw = str(material.get("raw_date") or "")
            raw_short = raw[11:19] if len(raw) >= 19 else raw
            side = "（相反说法）" if material.get("conflict") else ""
            old = "（旧闻）" if material.get("stale") else ""
            line = f"{when_short or '?'} 收到{side}{old}：{material.get('text') or ''}"
            if raw_short and raw_short != when_short:
                line += f"（原料 {raw_short}）"
            group_lines.append(line)
        if any(m.get("conflict") for m in materials):
            sides: list[str] = []
            for material in materials:
                snippet = _short(material.get("text"), 48)
                if snippet and snippet not in sides:
                    sides.append(snippet)
            headline = " / ".join(sides[:2])
        symbols_sorted = sorted(
            {str(s).upper() for m in materials for s in (m.get("symbols") or [])}
        )
        group_out = {
            "group_id": f"src:{card}",
            "source_group": card,
            "card_id": card,
            "topic": symbols_sorted[0] if symbols_sorted else card,
            "headline": headline,
            "symbols": symbols_sorted,
            "is_conflict": bool(any(m.get("conflict") for m in materials) or cand["is_conflict"]),
            "conflict": bool(any(m.get("conflict") for m in materials) or cand["is_conflict"]),
            "counter_evidence": bool(cand["counter_evidence"]),
            "stale": bool(materials and all(m.get("stale") for m in materials)),
            "has_trigger": bool(cand["has_trigger"]),
            "has_pending": bool(cand["has_pending"]),
            "latest_at": cand["latest_at"],
            "first_at": group.get("first_at"),
            "variant_count": max(int(group.get("variant_count") or 0), len(materials)),
            "new_count": sum(1 for m in materials if m.get("new_for_observer")),
            "relevance": {
                "score": round(float(cand["score"]), 3),
                "reasons": list(dict.fromkeys(cand["reasons"])),
            },
            "materials": materials,
            "variants": materials,
            "text": "；".join(group_lines),
        }
        groups_out.append(group_out)

    # Trigger status: never expose a variant the observer did not get.
    trigger = {
        "variant_id": trigger_variant_id,
        "available": False,
        "status": "not_requested" if not trigger_variant_id else "not_received_or_not_visible",
        "group_id": None,
        "actionable_at": None,
        "known_at": None,
    }
    if trigger_variant_id:
        for group in groups_out:
            hit = next(
                (m for m in group["materials"] if m["variant_id"] == trigger_variant_id),
                None,
            )
            if hit is not None:
                trigger.update(
                    {
                        "available": bool(hit.get("actionable")),
                        "status": "available" if hit.get("actionable") else "not_yet_actionable",
                        "group_id": group["group_id"],
                        "actionable_at": hit.get("actionable_at"),
                        "known_at": hit.get("delivered_at"),
                    }
                )
                break
        else:
            knowledge = lifecycle.observer_knowledge(observer, trigger_variant_id, now=now_dt)
            if knowledge.get("known_at") is not None and knowledge["known_at"] <= now_dt:
                known_at = knowledge["known_at"]
                if str(trigger_variant_id) not in pending_set and known_at < start:
                    # The version was already known before the attention window:
                    # a duplicate exposure / re-promotion to the same observer is
                    # not a new change and must not re-trigger.
                    trigger.update(
                        {
                            "status": "already_known",
                            "known_at": _iso(known_at),
                        }
                    )
                else:
                    trigger.update(
                        {
                            "status": "known_but_not_selected",
                            "known_at": _iso(known_at),
                        }
                    )

    stats["selected_groups"] = len(groups_out)
    stats["omitted_groups"] = max(0, len(group_map) - len(groups_out))
    return {
        "observer": observer,
        "now": _iso(now_dt),
        "window": {"start": start_iso, "end": end_iso, "lookback_seconds": lookback},
        "groups": groups_out,
        "trigger": trigger,
        "changed": bool(groups_out),
        "stats": stats,
    }



__all__ = [
    "DIRECTION_UP",
    "DIRECTION_DOWN",
    "DIRECTION_NEUTRAL",
    "DIRECTION_UNKNOWN",
    "build_change_groups",
    "build_memory_candidates",
    "list_obligations",
    "list_personal_experiences",
]
