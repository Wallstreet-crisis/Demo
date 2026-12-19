"""Bounded per-account reader materials and deterministic bot reaction helpers.

M1 timed bot reactions read only the materials actually received by the acting
account up to ``now``, grouped by source card so same-source contradiction is
kept as one group.  ``commonbot_context`` re-exports the old context dataclasses
and these helpers for compatibility.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from uuid import UUID, uuid4, uuid5

from ifrontier.infra.sqlite.ledger import AccountSnapshot, get_snapshot


@dataclass
class CommonBotMarketTrends:
    symbol_price_series: Dict[str, List[float]] = field(default_factory=dict)
    market_price_series: Dict[str, List[float]] = field(default_factory=dict)
    market_quotes: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    market_phase: str | None = None


@dataclass
class CommonBotSharedContext:
    cohort_id: str
    account_id: str
    cash: float
    positions: Dict[str, float]
    pnl: Optional[float]
    updated_at: datetime
    recent_news_texts: List[str] = field(default_factory=list)
    recent_news_items: List[Dict[str, Any]] = field(default_factory=list) # [{text, delivered_at}]
    recent_variant_ids: List[str] = field(default_factory=list)
    trends: CommonBotMarketTrends = field(default_factory=CommonBotMarketTrends)


def build_context_from_account_snapshot(
    *,
    cohort_id: str,
    account_snapshot: AccountSnapshot,
    recent_news_texts: List[str],
    recent_variant_ids: List[str],
    recent_news_items: List[Dict[str, Any]] | None = None,
    trends: CommonBotMarketTrends | None = None,
) -> CommonBotSharedContext:
    return CommonBotSharedContext(
        cohort_id=cohort_id,
        account_id=account_snapshot.account_id,
        cash=float(account_snapshot.cash),
        positions=dict(account_snapshot.positions or {}),
        pnl=None,
        updated_at=datetime.now(timezone.utc),
        recent_news_texts=list(recent_news_texts),
        recent_news_items=list(recent_news_items or []),
        recent_variant_ids=list(recent_variant_ids),
        trends=trends or CommonBotMarketTrends(),
    )


def load_account_snapshot(account_id: str) -> AccountSnapshot:
    return get_snapshot(account_id)


# M1 timed reaction helpers: bounded per-account reader material + decisions.

_DEFAULT_SYMBOLS = ["BLUEGOLD", "MARS_GEN", "CIVILBANK", "NEURALINK"]
_DEFAULT_ATTENTION_PROB = 0.4


def parse_time(value: Any, *, name: str = "timestamp") -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
    else:
        raise ValueError(f"invalid {name}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_time(value: Any, *, name: str = "timestamp") -> str:
    return parse_time(value, name=name).isoformat()


def _current_room_id() -> str:
    try:
        from ifrontier.infra.sqlite.db import room_id_var

        return str(room_id_var.get() or "")
    except Exception:
        return ""


def timing_mode() -> str:
    """Return ``timed`` (new default), ``legacy`` or ``immediate``.

    ``news_time.timing_mode`` owns the production default.  When the module is
    unavailable (unit tests of low-level helpers) fall back to the env/default
    ``timed``; never silently turn the new default off.
    """

    try:
        from ifrontier.services import news_time as news_time_service

        fn = getattr(news_time_service, "timing_mode", None)
        if callable(fn):
            mode = str(fn() or "").strip().lower()
            if mode:
                return mode
    except Exception:
        pass
    return str(os.getenv("IF_NEWS_TIMING_MODE") or "timed").strip().lower() or "timed"


def timing_mode_is_legacy() -> bool:
    return timing_mode() in {"legacy", "immediate"}


def stable_unit_interval(*parts: Any) -> float:
    raw = "|".join(str(p if p is not None else "") for p in parts)
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def stable_seed(*parts: Any) -> int:
    raw = "|".join(str(p if p is not None else "") for p in parts)
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") & 0x7FFFFFFFFFFFFFFF


def _env_float(name: str, default: float) -> float:
    try:
        raw = os.getenv(name)
        if raw is None or str(raw).strip() == "":
            return float(default)
        return float(raw)
    except Exception:
        return float(default)


def _cohort_is_slow(cohort: Any) -> bool:
    delay_class = str(getattr(cohort, "reaction_delay_class", "") or "").strip().lower()
    if delay_class:
        return delay_class in {"slow", "institution", "institutional", "slow_institution"}
    persona = str(getattr(cohort, "persona", "") or "").strip().lower()
    if persona in {"institution", "institutional"}:
        return True
    cid = str(getattr(cohort, "cohort_id", "") or "").lower()
    return cid.startswith("inst") or "institution" in cid or "insider" in cid


def reaction_delay_for_cohort(
    cohort: Any,
    *,
    kind: str,
    variant_id: str,
    account_id: str,
    source_group: str = "",
    correlation_id: str = "",
    trigger_event_id: str = "",
) -> Dict[str, Any]:
    """Deterministic per-cohort reaction delay in room seconds.

    Ordinary cohorts use 12–24s, slower institution cohorts 28–55s (env /
    cohort-configurable).  The sampled value and seed material are returned so
    the caller can persist them in the task payload; a restart re-reads the
    payload instead of resampling.  In legacy/immediate mode the delay is 0.
    """

    slow = _cohort_is_slow(cohort)
    if slow:
        default_min, default_max = 28.0, 55.0
        env_min = "IF_NEWS_BOT_SLOW_REACTION_DELAY_MIN"
        env_max = "IF_NEWS_BOT_SLOW_REACTION_DELAY_MAX"
    else:
        default_min, default_max = 12.0, 24.0
        env_min = "IF_NEWS_BOT_REACTION_DELAY_MIN"
        env_max = "IF_NEWS_BOT_REACTION_DELAY_MAX"
    raw_min = getattr(cohort, "reaction_delay_min", None)
    raw_max = getattr(cohort, "reaction_delay_max", None)
    lo = float(raw_min) if raw_min is not None else _env_float(env_min, default_min)
    hi = float(raw_max) if raw_max is not None else _env_float(env_max, default_max)
    if hi < lo:
        lo, hi = hi, lo
    lo = max(0.0, lo)
    hi = max(lo, hi)
    seed_parts = (
        "bot-delay",
        _current_room_id(),
        kind,
        variant_id,
        account_id,
        getattr(cohort, "cohort_id", ""),
        source_group,
        correlation_id,
        trigger_event_id,
    )
    roll = stable_unit_interval(*seed_parts)
    if timing_mode_is_legacy():
        delay = 0.0
    else:
        delay = round(lo + roll * (hi - lo), 3)
    return {
        "delay_seconds": float(delay),
        "min_seconds": float(lo),
        "max_seconds": float(hi),
        "slow": bool(slow),
        "roll": float(roll),
        "seed": stable_seed(*seed_parts),
        "timing_mode": timing_mode(),
    }


def attention_draw(
    *,
    variant_id: str,
    event_id: str,
    cohort_id: str,
    force: bool = False,
    channel: str = "",
    trigger_kind: str = "broadcast",
) -> Dict[str, Any]:
    """Deterministic attention roll stored in the task payload."""

    if trigger_kind == "delivery" or force or str(channel or "") == "GLOBAL_MANDATORY":
        return {"attention": True, "roll": 0.0, "probability": 1.0, "reason": "forced_or_direct"}
    prob = _env_float("IF_NEWS_BOT_BROADCAST_ATTENTION_PROB", _DEFAULT_ATTENTION_PROB)
    prob = max(0.0, min(1.0, prob))
    roll = stable_unit_interval("bot-attention", _current_room_id(), variant_id, event_id, cohort_id)
    return {
        "attention": bool(roll <= prob),
        "roll": float(roll),
        "probability": float(prob),
        "reason": "attention_gate",
    }


def task_payload(task: Any) -> Dict[str, Any]:
    if isinstance(task, Mapping):
        raw = task.get("payload")
    else:
        raw = getattr(task, "payload", None)
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return dict(parsed) if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def task_field(task: Any, key: str, default: Any = None) -> Any:
    if isinstance(task, Mapping):
        return task.get(key, default)
    return getattr(task, key, default)


def _material_source_group(material: Mapping[str, Any]) -> str:
    return str(
        material.get("source_group")
        or material.get("card_id")
        or material.get("source_id")
        or ""
    )


def _material_delivered_at(material: Mapping[str, Any]) -> Optional[datetime]:
    for key in ("actionable_at", "delivered_at", "first_received_at", "published_at"):
        raw = material.get(key)
        if raw:
            try:
                return parse_time(raw, name=key)
            except Exception:
                continue
    return None


def _material_actionable_at(material: Mapping[str, Any]) -> Optional[datetime]:
    raw = material.get("actionable_at")
    if raw:
        try:
            return parse_time(raw, name="actionable_at")
        except Exception:
            pass
    candidates: List[datetime] = []
    for key in ("delivered_at", "first_received_at"):
        raw = material.get(key)
        if raw:
            try:
                candidates.append(parse_time(raw, name=key))
            except Exception:
                pass
    try:
        raw_eff = material.get("effective_at")
        if raw_eff:
            candidates.append(parse_time(raw_eff, name="effective_at"))
    except Exception:
        pass
    return max(candidates) if candidates else _material_delivered_at(material)


def _material_is_actionable(material: Mapping[str, Any], now: datetime) -> bool:
    explicit = material.get("actionable")
    if explicit is False:
        return False
    at = _material_actionable_at(material)
    return at is None or at <= now


def material_to_reader_ctx(material: Mapping[str, Any]) -> Dict[str, Any]:
    source_group = _material_source_group(material)
    claim = material.get("visible_claim")
    if claim is None:
        claim = material.get("claim")
    return {
        "variant_id": str(material.get("variant_id") or ""),
        "text": str(material.get("text") or ""),
        "author_id": str(material.get("author_id") or ""),
        "mutation_depth": int(material.get("mutation_depth") or 0),
        "symbols": list(material.get("symbols") or []),
        "kind": str(material.get("kind") or "UNKNOWN"),
        "source_id": source_group,
        "parent_variant_id": material.get("parent_variant_id"),
        "root_variant_id": material.get("root_variant_id"),
        "published_at": material.get("published_at") or "",
        "visible_claim": claim,
        "claim_text": material.get("claim_text") or "",
        "claim_panel": material.get("claim_panel") or "",
    }


def _visible_material_trace(material: Mapping[str, Any]) -> Dict[str, Any]:
    """Only reader-visible fields; never copies hidden truth/risk keys."""

    keys = (
        "variant_id",
        "card_id",
        "source_group",
        "kind",
        "text",
        "symbols",
        "author_id",
        "mutation_depth",
        "published_at",
        "delivered_at",
        "effective_at",
        "actionable_at",
        "stale",
        "conflict",
        "is_correction",
    )
    out = {key: material.get(key) for key in keys if key in material}
    claim = material.get("visible_claim")
    if claim is None:
        claim = material.get("claim")
    out["visible_claim"] = claim
    out["claim_text"] = material.get("claim_text") or ""
    out["claim_panel"] = material.get("claim_panel") or ""
    return out


def _select_bounded_materials(
    materials: Sequence[Mapping[str, Any]],
    *,
    trigger_variant_id: str,
    now: datetime,
    max_groups: int = 2,
    max_variants_per_group: int = 8,
    max_total: int = 16,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Group by source card, keep the trigger's group + at most one other.

    Only reader-visible, actually-received materials are passed in by the
    caller.  The trigger group is always kept first so a same-source counter
    cannot be crowded out by unrelated hot news.  Everything is bounded.
    """

    by_group: Dict[str, List[Dict[str, Any]]] = {}
    trigger_group = ""
    for raw in materials:
        if not isinstance(raw, Mapping):
            continue
        vid = str(raw.get("variant_id") or "")
        if not vid:
            continue
        group = _material_source_group(raw)
        item = dict(raw)
        item["variant_id"] = vid
        item["source_group"] = group
        item["card_id"] = str(item.get("card_id") or group)
        by_group.setdefault(group, []).append(item)
        if vid == trigger_variant_id:
            trigger_group = group

    def _sort_key(item: Mapping[str, Any]) -> Tuple[int, float, str]:
        at = _material_actionable_at(item)
        ts = at.timestamp() if at else 0.0
        # Keep both sides of a same-source conflict: newest and trigger first.
        return (0 if item.get("variant_id") == trigger_variant_id else 1, -ts, str(item.get("variant_id") or ""))

    groups: List[Tuple[int, str, List[Dict[str, Any]]]] = []
    for group, items in by_group.items():
        items.sort(key=_sort_key)
        priority = 0 if group == trigger_group else 1
        latest = 0.0
        for item in items:
            at = _material_actionable_at(item)
            if at:
                latest = max(latest, at.timestamp())
        groups.append((priority, -latest, items))  # type: ignore[arg-type]
    groups.sort(key=lambda row: (row[0], row[1]))

    chosen_groups: List[Dict[str, Any]] = []
    chosen_flat: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for _priority, _latest, items in groups[: max(1, int(max_groups))]:
        group = _material_source_group(items[0])
        picked: List[Dict[str, Any]] = []
        for item in items:
            if len(picked) >= max_variants_per_group:
                break
            if len(chosen_flat) >= max_total:
                break
            vid = str(item.get("variant_id") or "")
            if not vid or vid in seen:
                continue
            seen.add(vid)
            picked.append(item)
            chosen_flat.append(item)
        if picked:
            fetched = [m for m in picked if _material_is_actionable(m, now)]
            selected = [m for m in picked if _material_is_actionable(m, now)]
            if selected or any(m.get("variant_id") == trigger_variant_id for m in picked):
                chosen_groups.append(
                    {
                        "source_group": group,
                        "materials": fetched,
                        "all_variant_ids": [m["variant_id"] for m in picked],
                        "contains_trigger": any(
                            m.get("variant_id") == trigger_variant_id for m in picked
                        ),
                    }
                )
    return chosen_groups, chosen_flat


def _fallback_materials(
    account_id: str,
    *,
    now: datetime,
    trigger_variant_id: Optional[str],
    symbols: Optional[Sequence[str]] = None,
    max_rows: int = 60,
) -> List[Dict[str, Any]]:
    from ifrontier.infra.sqlite.db import get_connection
    from ifrontier.services.news import NewsService

    conn = get_connection()
    now_iso = iso_time(now)
    try:
        rows = conn.execute(
            "SELECT variant_id, MIN(delivered_at) AS delivered_at FROM news_deliveries "
            "WHERE lower(to_player_id) = lower(?) AND delivered_at <= ? "
            "GROUP BY variant_id ORDER BY delivered_at DESC LIMIT ?",
            (str(account_id), now_iso, int(max_rows)),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    receipt_effective: Dict[str, str] = {}
    try:
        rrows = conn.execute(
            "SELECT variant_id, MIN(effective_at) AS effective_at FROM news_delivery_receipts "
            "WHERE lower(user_id) = lower(?) GROUP BY variant_id",
            (str(account_id),),
        ).fetchall()
        for row in rrows:
            if row["variant_id"] and row["effective_at"]:
                receipt_effective[str(row["variant_id"])] = str(row["effective_at"])
    except sqlite3.OperationalError:
        pass
    from ifrontier.infra.sqlite.event_store import SqliteEventStore

    service = NewsService(SqliteEventStore())
    out: List[Dict[str, Any]] = []
    wanted_symbols = {str(s).upper() for s in (symbols or []) if s}
    for row in rows:
        vid = str(row["variant_id"] or "")
        if not vid:
            continue
        ctx = service.get_variant_context(variant_id=vid)
        if not ctx:
            continue
        delivered = str(row["delivered_at"] or "")
        effective = str(receipt_effective.get(vid) or delivered)
        try:
            actionable = max(parse_time(delivered), parse_time(effective)) if delivered else parse_time(effective)
        except Exception:
            actionable = None
        if actionable is not None and actionable > now:
            # Keep a not-yet-actionable trigger so the handler can DEFER; other
            # future materials simply do not participate yet.
            if vid != trigger_variant_id:
                continue
        material = {
            **ctx,
            "card_id": str(ctx.get("source_id") or ""),
            "source_group": str(ctx.get("source_id") or ""),
            "visible_claim": ctx.get("visible_claim"),
            "claim": ctx.get("visible_claim"),
            "claim_text": ctx.get("claim_text") or "",
            "claim_panel": ctx.get("claim_panel") or "",
            "delivered_at": delivered,
            "first_received_at": delivered,
            "effective_at": effective,
            "actionable_at": actionable.isoformat() if actionable else delivered,
            "actionable": bool(actionable is None or actionable <= now),
            "received": True,
            "delivered": True,
        }
        out.append(material)
    # Relevance: trigger + same-source group + matching symbols first.  The SQL
    # row limit already keeps this bounded; no full-history scan.
    by_id = {str(m.get("variant_id") or ""): m for m in out}
    trigger = by_id.get(str(trigger_variant_id or ""))
    ordered: List[Dict[str, Any]] = []
    if trigger is not None:
        ordered.append(trigger)
        tg = _material_source_group(trigger)
    else:
        tg = ""
    for m in out:
        if m.get("variant_id") == (trigger.get("variant_id") if trigger else None):
            continue
        if tg and _material_source_group(m) == tg:
            ordered.append(m)
    for m in out:
        if m in ordered:
            continue
        if wanted_symbols and not (set(str(s).upper() for s in (m.get("symbols") or [])) & wanted_symbols):
            continue
        ordered.append(m)
    return ordered


def build_account_reader_context(
    *,
    account_id: str,
    now: datetime,
    trigger_variant_id: str,
    symbols: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Build bounded, account-isolated visible material for one bot decision.

    Prefers ``news_reader_context.build_reader_context`` from history-memory.
    Falls back to a bounded SQL read of THIS account's deliveries only when
    that module is absent or fails.  Never reads another account's inbox or
    hidden truth.  The returned ``materials`` are only materials actionable at
    ``now``; the trigger itself is always represented (possibly not actionable
    yet, so the caller can DEFER).
    """

    now_dt = parse_time(now)
    source = "history"
    raw_groups: List[Dict[str, Any]] = []
    raw_materials: List[Dict[str, Any]] = []
    trigger_available: Optional[bool] = None
    trigger_status = ""
    history_bounded: Dict[str, Any] = {}
    history_changed: Optional[bool] = None
    history_needs_model: Optional[bool] = None
    try:
        from ifrontier.services import news_reader_context as reader_context_service

        ctx = reader_context_service.build_reader_context(
            account_id,
            now=now_dt,
            trigger_variant_id=trigger_variant_id,
            # A scheduled task may fire after a closed-market deferral: the
            # trigger was actually received earlier but can be older than the
            # "new changes" lookback.  Pending task triggers must stay visible
            # (observer_history keeps them, marked stale if old) so the due
            # handler re-evaluates instead of falsely missing a received item.
            pending_variant_ids=[trigger_variant_id] if trigger_variant_id else None,
            symbols=list(symbols) if symbols else None,
            token_budget=400,
            max_new_groups=2,
            max_memories=1,
        )
        if isinstance(ctx, Mapping):
            history_bounded = dict(ctx.get("bounded") or {})
            history_changed = ctx.get("changed")
            history_needs_model = ctx.get("needs_model_call")
            if ctx.get("trigger_available") is not None:
                trigger_available = bool(ctx.get("trigger_available"))
            trigger_status = str(ctx.get("trigger_status") or "")
            # history-memory final contract exposes ``groups``; the earlier
            # preview exposed ``changes``.  Accept both without falling back to
            # SQL just because one key is absent.
            groups = ctx.get("groups")
            if groups is None:
                groups = ctx.get("changes") or []
            for group in groups:
                if isinstance(group, Mapping):
                    raw_groups.append(dict(group))
                    variants = group.get("variants")
                    if variants is None:
                        variants = group.get("materials") or []
                    for variant in variants:
                        if isinstance(variant, Mapping):
                            raw_materials.append(dict(variant))
            for material in ctx.get("materials") or []:
                if isinstance(material, Mapping):
                    item = dict(material)
                    if item.get("visible_claim") is None and item.get("claim") is not None:
                        item["visible_claim"] = item.get("claim")
                    raw_materials.append(item)
            if not raw_materials and not raw_groups:
                source = "history_empty"
    except Exception:
        source = "fallback"

    def _from_history() -> bool:
        return source in {"history", "history_empty"}

    # Use the bounded SQL fallback only when history-memory is unavailable or
    # raised.  When it returns a valid context we trust it even if a field is
    # absent: a missing trigger there means "not actually received/visible",
    # and silently re-reading SQL would hide that and blur the single source
    # of truth.  Trigger availability is derived from the materials below.
    if not _from_history():
        fallback = _fallback_materials(
            account_id,
            now=now_dt,
            trigger_variant_id=trigger_variant_id,
            symbols=symbols,
        )
        source = "fallback"
        raw_materials = fallback
        raw_groups = []
        trigger_available = None
        trigger_status = ""

    # De-duplicate by variant id; keep the first (history order).  Only this
    # account's received materials were supplied above.
    deduped: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for m in raw_materials:
        vid = str(m.get("variant_id") or "")
        if not vid or vid in seen:
            continue
        seen.add(vid)
        item = dict(m)
        item["variant_id"] = vid
        if item.get("visible_claim") is None and item.get("claim") is not None:
            item["visible_claim"] = item.get("claim")
        deduped.append(item)
    trigger_items = [m for m in deduped if m["variant_id"] == trigger_variant_id]
    trigger_material = trigger_items[0] if trigger_items else None
    trigger_actionable_at = (
        _material_actionable_at(trigger_material) if trigger_material is not None else None
    )
    if trigger_material is not None:
        trigger_available = bool(_material_is_actionable(trigger_material, now_dt))
        if not trigger_available:
            trigger_status = "not_yet_actionable"
        elif not trigger_status:
            trigger_status = "available"
    elif trigger_available is None:
        trigger_available = False
        trigger_status = trigger_status or "not_received_or_not_visible"
    elif trigger_available is False and not trigger_status:
        trigger_status = "not_received_or_not_visible"

    groups, all_materials = _select_bounded_materials(
        deduped,
        trigger_variant_id=trigger_variant_id,
        now=now_dt,
        max_groups=2,
        max_variants_per_group=8,
        max_total=16,
    )
    # Materials used for the decision are the actionable subset only.  The
    # trigger itself may be present but not actionable yet -> caller DEFERs.
    actionable_materials = [
        m for m in all_materials if _material_is_actionable(m, now_dt)
    ]
    trigger_in_actionable = any(m["variant_id"] == trigger_variant_id for m in actionable_materials)
    # Ensure trigger is in the engine even if a stale history flag kept it out
    # of "actionable"; deferral is handled before this function is called by
    # reading trigger_material directly.
    groups_out: List[Dict[str, Any]] = []
    for group in groups:
        variants = [m for m in group.get("materials") or [] if _material_is_actionable(m, now_dt)]
        groups_out.append(
            {
                "source_group": group.get("source_group") or "",
                "materials": variants,
                "variant_ids": [m["variant_id"] for m in variants],
                "is_conflict": bool(
                    len({str(m.get("direction") or m.get("impact_direction") or "") for m in variants}) > 1
                ),
            }
        )
    return {
        "account_id": account_id,
        "now": now_dt.isoformat(),
        "trigger_variant_id": trigger_variant_id,
        "source": source,
        "history_changed": history_changed,
        "history_needs_model_call": history_needs_model,
        "trigger_material": trigger_material,
        "trigger_actionable_at": trigger_actionable_at.isoformat() if trigger_actionable_at else None,
        "trigger_available": bool(trigger_available),
        "trigger_status": trigger_status,
        "trigger_in_actionable": trigger_in_actionable,
        "groups": groups_out,
        "materials": actionable_materials,
        "all_materials": all_materials,
        "bounded": {
            **history_bounded,
            "max_groups": 2,
            "max_variants_per_group": 8,
            "max_total": 16,
            "materials_loaded": len(deduped),
            "materials_actionable": len(actionable_materials),
        },
    }


def build_decision_engine(
    materials: Sequence[Mapping[str, Any]],
    *,
    force: bool,
    now: datetime,
    fresh_source_group: str = "",
) -> Tuple[Any, Dict[str, Any]]:
    """Fresh per-account NewsIntelligenceEngine from received visible materials.

    Signal age is anchored at each material's actual actionable time (bounded
    by now), so old material decays instead of being re-aged to zero on every
    reaction.  No runner-shared engine state is touched.
    """

    from ifrontier.services.news_intelligence import (
        NewsIntelligenceEngine,
        build_reader_view,
    )

    engine = NewsIntelligenceEngine()
    views: Dict[str, Any] = {}
    now_dt = parse_time(now)
    for material in materials:
        vid = str(material.get("variant_id") or "")
        if not vid:
            continue
        ctx = material_to_reader_ctx(material)
        view = build_reader_view(variant_id=vid, ctx=ctx)
        if not view.symbols:
            fallback_ctx = dict(ctx)
            fallback_ctx["symbols"] = list(_DEFAULT_SYMBOLS)
            view = build_reader_view(variant_id=vid, ctx=fallback_ctx)
        if fresh_source_group and _material_source_group(material) == fresh_source_group:
            at = now_dt
        else:
            at = _material_actionable_at(material) or now_dt
            if at > now_dt:
                at = now_dt
        signal = engine.build_reader_signal(view, force=bool(force), now=at)
        engine.ingest(signal)
        views[vid] = view
    return engine, views


def process_scheduled_reaction(runner: Any, task: Any, now: Any = None) -> Dict[str, Any]:
    """Execute one due bot reaction task against the account's visible material.

    Contract with time-core (M1):
      * returns ``status`` in DONE / MISSED / DEFERRED / EXPIRED;
      * MISSED: terminal, not retried; DEFERRED: ``due_at`` = next open, the
        caller re-queues the same task without consuming expiry;
      * events are JSON-able dicts (decision/trade/fill events).

    The handler never uses the runner-shared NewsIntelligenceEngine.  It builds
    a fresh per-account engine from received, actionable material, groups
    same-source conflict, checks deterministic coverage/fingerprint state
    (O(1) event rows) and uses real cancel/replace + matching for orders.
    """

    from ifrontier.services.game_time import economic_now, load_game_time_config_from_env
    from ifrontier.services.market_session import MarketPhase
    from ifrontier.services import commonbot_scheduled as sched

    now_dt = parse_time(now if now is not None else economic_now(), name="now")
    payload = task_payload(task)
    kind = str(task_field(task, "kind", "") or "").strip()
    task_id = str(task_field(task, "task_id", "") or payload.get("task_id") or "")
    dedupe_key = str(task_field(task, "dedupe_key", "") or payload.get("dedupe_key") or "")
    variant_id = str(
        payload.get("variant_id") or task_field(task, "variant_id", "") or ""
    )
    base = {
        "task_id": task_id,
        "dedupe_key": dedupe_key,
        "kind": kind,
        "variant_id": variant_id,
        "decided_at": now_dt.isoformat(),
    }

    if kind == "NEWS_REACTION_MM":
        # Market-maker guidance is applied in MarketMaker.tick_once at the
        # first valid quote round after receipt+delay.  Never double-consume.
        return {**base, "status": "DONE", "outcome": "SKIPPED_MM_TASK", "events": [], "reason": "MM_GUIDANCE_HANDLED_BY_TICK"}
    if kind not in {"NEWS_REACTION_BOT_BROADCAST", "NEWS_REACTION_BOT_DELIVERY"}:
        return {**base, "status": "DONE", "outcome": "SKIPPED_UNSUPPORTED_KIND", "events": [], "reason": "UNSUPPORTED_KIND"}

    expires_raw = task_field(task, "expires_at", None)
    if expires_raw:
        try:
            if now_dt >= parse_time(expires_raw, name="expires_at"):
                return {
                    **base,
                    "status": "EXPIRED",
                    "outcome": "EXPIRED",
                    "events": [],
                    "reason": "TASK_EXPIRED_BEFORE_ACTIONABLE",
                }
        except Exception:
            pass

    trigger_kind = str(
        payload.get("trigger_kind")
        or ("broadcast" if kind == "NEWS_REACTION_BOT_BROADCAST" else "delivery")
    )
    if payload.get("attention") is False:
        return {
            **base,
            "status": "DONE",
            "outcome": "SKIPPED_ATTENTION",
            "events": [],
            "reason": "BROADCAST_ATTENTION_MISS",
            "attention": False,
            "attention_roll": payload.get("attention_roll"),
        }

    cohort_id = str(payload.get("cohort_id") or task_field(task, "cohort_id", "") or "")
    account_id = str(
        payload.get("account_id")
        or task_field(task, "target_id", "")
        or task_field(task, "actor_id", "")
        or ""
    )
    if not variant_id or not account_id:
        return {**base, "status": "MISSED", "outcome": "MISSED", "events": [], "reason": "TASK_IDENTITY_INCOMPLETE"}

    cfg = load_game_time_config_from_env()
    phase = sched.market_phase_at(now_dt, cfg=cfg)
    if phase != MarketPhase.TRADING:
        due = sched.next_market_open(now_dt, cfg=cfg)
        if due <= now_dt:
            due = now_dt + timedelta(seconds=1)
        return {
            **base,
            "status": "DEFERRED",
            "outcome": "DEFERRED_MARKET_CLOSED",
            "events": [],
            "reason": "MARKET_CLOSED",
            "market_phase": phase.value,
            "due_at": due.isoformat(),
            "account_id": account_id,
            "cohort_id": cohort_id,
        }

    cohort = next((c for c in getattr(runner, "_cohorts", []) if c.account_id == account_id), None)
    if cohort is None and cohort_id:
        cohort = next((c for c in getattr(runner, "_cohorts", []) if c.cohort_id == cohort_id), None)
    if cohort is None:
        return {**base, "status": "MISSED", "outcome": "MISSED", "events": [], "reason": "UNKNOWN_COHORT", "account_id": account_id, "cohort_id": cohort_id}
    account_id = cohort.account_id
    cohort_id = cohort.cohort_id
    base.update({"account_id": account_id, "cohort_id": cohort_id})

    symbols_hint = payload.get("symbols")
    ctx = build_account_reader_context(
        account_id=account_id,
        now=now_dt,
        trigger_variant_id=variant_id,
        symbols=symbols_hint if isinstance(symbols_hint, (list, tuple)) else None,
    )
    trigger_material = ctx.get("trigger_material")
    trigger_at_raw = ctx.get("trigger_actionable_at")
    trigger_at: Optional[datetime] = None
    if trigger_at_raw:
        try:
            trigger_at = parse_time(trigger_at_raw, name="trigger_actionable_at")
        except Exception:
            trigger_at = None
    if trigger_material is None or not bool(ctx.get("trigger_available")):
        if trigger_material is not None and trigger_at is not None and trigger_at > now_dt:
            return {
                **base,
                "status": "DEFERRED",
                "outcome": "DEFERRED_NOT_ACTIONABLE",
                "events": [],
                "reason": "TRIGGER_NOT_YET_ACTIONABLE",
                "due_at": trigger_at.isoformat(),
                "context_source": ctx.get("source"),
            }
        return {
            **base,
            "status": "MISSED",
            "outcome": "MISSED",
            "events": [],
            "reason": "TRIGGER_NOT_RECEIVED_OR_NOT_VISIBLE",
            "trigger_status": ctx.get("trigger_status"),
            "context_source": ctx.get("source"),
        }

    materials: List[Dict[str, Any]] = list(ctx.get("materials") or [])
    if not any(str(m.get("variant_id") or "") == variant_id for m in materials):
        materials.insert(0, dict(trigger_material))
    source_group = str(
        payload.get("source_group")
        or task_field(task, "source_group", "")
        or _material_source_group(trigger_material)
        or ""
    )
    base["source_group"] = source_group
    # Dedupe/coalescing is per account + source_group: only the trigger's
    # same-source group is marked as decided/covered.  Other source groups that
    # happen to be visible in the bounded context are evidence for this
    # decision, but their own tasks must still run (a different card is not a
    # duplicate of this one).
    trigger_group = _material_source_group(trigger_material)
    group_materials = [
        m for m in materials if _material_source_group(m) == trigger_group
    ]
    if not any(str(m.get("variant_id") or "") == variant_id for m in group_materials):
        group_materials.insert(0, dict(trigger_material))
    fp = sched.material_fingerprint(group_materials)
    context_fp = sched.material_fingerprint(materials)
    covered_now = [
        str(m.get("variant_id") or "") for m in group_materials if m.get("variant_id")
    ]
    # Design 28 / M2.3: cheap deterministic conflict behavior differences.  A
    # cohort configured as "first_arrival" only compares the earliest received
    # version of this source group; "latest_arrival" only compares the newest.
    # They never inspect hidden truth or call an LLM; all other groups remain
    # visible evidence.  The default "conflict_hold" keeps the existing rule
    # (and therefore the existing counter-evidence acceptance tests).
    attention_style = str(getattr(cohort, "attention_style", "conflict_hold") or "conflict_hold").strip().lower()
    if attention_style in {"first_arrival", "latest_arrival"} and len(group_materials) > 1:
        def _arrival_key(material: Dict[str, Any]) -> tuple[str, str]:
            return (
                str(material.get("delivered_at") or material.get("actionable_at") or ""),
                str(material.get("variant_id") or ""),
            )

        chosen = min(group_materials, key=_arrival_key) if attention_style == "first_arrival" else max(group_materials, key=_arrival_key)
        chosen_group = _material_source_group(chosen)
        materials = [
            m for m in materials if _material_source_group(m) != chosen_group
        ]
        materials.append(chosen)

    # O(1) deterministic state lookup: exact version and material fingerprint.
    state = sched.load_reaction_state(account_id=account_id, source_group=source_group)
    account_covered = sched.state_covered_variant_ids(state.get("account") or {})
    group_state = state.get("group") or {}
    if variant_id in account_covered:
        return {
            **base,
            "status": "DONE",
            "outcome": "SKIPPED_DUPLICATE_VERSION",
            "events": [],
            "reason": "EXACT_VERSION_ALREADY_DECIDED",
            "material_fingerprint": fp,
            "context_fingerprint": context_fp,
            "covered_variant_ids": sorted(account_covered),
            "state_source": "deterministic_event_rows",
        }
    if group_state.get("last_fingerprint") == fp:
        return {
            **base,
            "status": "DONE",
            "outcome": "SKIPPED_MATERIAL_UNCHANGED",
            "events": [],
            "reason": "SAME_SOURCE_MATERIAL_ALREADY_DECIDED",
            "material_fingerprint": fp,
            "context_fingerprint": context_fp,
            "covered_variant_ids": sorted(account_covered | set(covered_now)),
            "state_source": "deterministic_event_rows",
            "previous_decision": group_state.get("last_decision"),
        }

    force = bool(payload.get("force")) or str(payload.get("channel") or "") == "GLOBAL_MANDATORY"
    try:
        engine, views = build_decision_engine(
            materials, force=force, now=now_dt, fresh_source_group=trigger_group
        )
    except Exception as exc:
        return {
            **base,
            "status": "MISSED",
            "outcome": "MISSED",
            "events": [],
            "reason": f"ENGINE_BUILD_FAILED:{exc}",
            "material_fingerprint": fp,
        }
    trigger_view = views.get(variant_id)
    if trigger_view is None:
        try:
            trigger_view = runner._reader_view(variant_id)
        except Exception:
            return {**base, "status": "MISSED", "outcome": "MISSED", "events": [], "reason": "TRIGGER_VIEW_FAILED"}

    recent_items = [
        {
            "variant_id": str(m.get("variant_id") or ""),
            "text": str(m.get("text") or ""),
            "delivered_at": m.get("delivered_at") or m.get("actionable_at") or "",
            "source_group": _material_source_group(m),
        }
        for m in materials[:8]
    ]
    try:
        shared = runner._build_shared_context(
            cohort=cohort,
            variant_id=variant_id,
            news_text=trigger_view.robot_news_text(),
            symbols=list(trigger_view.symbols),
            recent_news_items=recent_items,
        )
    except Exception:
        shared = None
    if shared is None:
        return {**base, "status": "MISSED", "outcome": "MISSED", "events": [], "reason": "ACCOUNT_CONTEXT_UNAVAILABLE"}

    corr = sched._task_correlation(task, payload)
    event_ref = str(
        payload.get("trigger_event_id")
        or payload.get("broadcast_event_id")
        or payload.get("delivery_id")
        or task_id
        or ""
    )
    trigger_payload = {
        "event_id": event_ref,
        "event_type": str(payload.get("trigger_event_type") or trigger_kind),
        "trigger_kind": trigger_kind,
        "variant_id": variant_id,
        "delivery_id": str(payload.get("delivery_id") or ""),
        "to_player_id": account_id,
        "from_actor_id": str(payload.get("from_actor_id") or ""),
        "delivery_reason": str(payload.get("delivery_reason") or ""),
        "channel": str(payload.get("channel") or ""),
        "correlation_id": str(corr),
        "task_id": task_id,
        "dedupe_key": dedupe_key,
        "material_fingerprint": fp,
        "context_fingerprint": context_fp,
        "attention": bool(payload.get("attention", True)),
        "attention_roll": payload.get("attention_roll"),
        "source_group": source_group,
        "force": force,
        "scheduled": True,
    }
    visible_groups = [
        {
            "source_group": g.get("source_group") or "",
            "is_conflict": bool(g.get("is_conflict")),
            "materials": list(g.get("materials") or []),
        }
        for g in (ctx.get("groups") or [])
    ]
    scheduled_meta = {
        "dedupe_key": dedupe_key,
        "task_id": task_id,
        "trigger_kind": trigger_kind,
        "material_fingerprint": fp,
        "context_fingerprint": context_fp,
        "covered_variant_ids": covered_now,
        "context_source": ctx.get("source"),
        "bounded": dict(ctx.get("bounded") or {}),
        "groups": visible_groups,
        "attention": bool(payload.get("attention", True)),
        "attention_roll": payload.get("attention_roll"),
        "delay_seconds": payload.get("delay_seconds"),
        "scheduled_at": payload.get("scheduled_at"),
        "trigger_actionable_at": ctx.get("trigger_actionable_at"),
    }
    scope_symbols = sorted(
        {
            str(s).upper()
            for s in list(trigger_view.symbols) + [m for g in visible_groups for mm in g["materials"] for m in (mm.get("symbols") or [])]
            if s
        }
    )
    open_before = sched.open_orders_brief(account_id, scope_symbols)
    outbox: Dict[str, Any] = {
        "order_ids": [],
        "cancelled_orders": [],
        "fills": [],
        "fill_events": [],
        "judged": [],
        "guidance_info": {},
        "guided_applied": False,
        "outcome": "",
    }
    emitted = runner._execute_cohort_reaction(
        cohort=cohort,
        reader=trigger_view,
        ctx=shared,
        variant_id=variant_id,
        corr=corr,
        market_phase=phase,
        trigger_kind=trigger_kind,
        trigger_payload=trigger_payload,
        now=now_dt,
        force=force,
        symbols_limit=None,
        allow_guidance=True,
        set_pending_on_closed=False,
        engine=engine,
        conflict_hold=bool(getattr(cohort, "conflict_hold", True)),
        replace_open_orders=True,
        scheduled_outcome=outbox,
        scheduled_meta=scheduled_meta,
    )

    outcome = str(outbox.get("outcome") or "HOLD")
    decision_id = str(
        uuid5(
            sched._REACTION_STATE_NS,
            f"decision:{account_id}:{source_group}:{fp}:{task_id}",
        )
    )
    sched.write_reaction_state(
        runner._event_store,
        account_id=account_id,
        source_group=source_group,
        now=now_dt,
        material_fingerprint_value=fp,
        covered_variant_ids=covered_now,
        trigger_variant_id=variant_id,
        task_id=task_id,
        trigger_kind=trigger_kind,
        outcome=outcome,
        decision_id=decision_id,
        extra={
            "task_dedupe_key": dedupe_key,
            "context_source": ctx.get("source"),
            "attention": bool(payload.get("attention", True)),
        },
    )
    # Design 28: separate first effective exposure / first read / first
    # judgment.  Once a real judgment is recorded for this account+version
    # group, later paid repeats of the same exact version must not re-trigger
    # an urgent reaction.  Marking is best-effort and never changes the order
    # or ledger result above.
    try:
        from ifrontier.infra.sqlite import news_flow as flow_db

        judged_ids = set(covered_now or [])
        if variant_id:
            judged_ids.add(str(variant_id))
        for judged_variant in judged_ids:
            flow_db.mark_judged(account_id, str(judged_variant), now_dt.isoformat())
    except Exception:  # noqa: BLE001 - bookkeeping must not fail a completed trade
        pass
    events: List[Dict[str, Any]] = []
    seen_event_ids: set[str] = set()
    for item in list(emitted or []) + list(outbox.get("fill_events") or []):
        event_dict = sched._event_to_dict(item)
        if not event_dict:
            continue
        eid = str(event_dict.get("event_id") or "")
        if eid and eid in seen_event_ids:
            continue
        if eid:
            seen_event_ids.add(eid)
        events.append(event_dict)
    guidance_info = outbox.get("guidance_info") or {}
    return {
        **base,
        "status": "DONE",
        "outcome": outcome,
        "events": events,
        "event_count": len(events),
        "order_ids": list(outbox.get("order_ids") or []),
        "cancelled_orders": list(outbox.get("cancelled_orders") or []),
        "open_orders_before": open_before,
        "fills": list(outbox.get("fills") or []),
        "fill_events": list(outbox.get("fill_events") or []),
        "decisions": list(outbox.get("judged") or []),
        "guidance": {
            "available": [
                {
                    "issuance_id": item.get("issuance_id"),
                    "guidance_id": item.get("guidance_id"),
                    "decision": item.get("decision"),
                }
                for item in (guidance_info.get("available") or [])
            ],
            "skipped": list(guidance_info.get("skipped") or []),
            "missed": list(guidance_info.get("missed") or []),
            "applied": bool(outbox.get("guided_applied")),
            "delivery": guidance_info.get("delivery"),
        },
        "reason": "EXECUTED" if outcome != "HOLD" else "EXECUTED_HOLD",
        "material_fingerprint": fp,
        "covered_variant_ids": covered_now,
        "context_source": ctx.get("source"),
        "context_materials": [_visible_material_trace(m) for m in materials],
        "context_groups": visible_groups,
        "context_bounded": dict(ctx.get("bounded") or {}),
        "decision_id": decision_id,
        "trigger_actionable_at": ctx.get("trigger_actionable_at"),
        "delay_seconds": payload.get("delay_seconds"),
        "attention": bool(payload.get("attention", True)),
        "state_source": "deterministic_event_rows",
    }
