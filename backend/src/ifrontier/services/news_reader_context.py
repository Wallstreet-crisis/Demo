"""Bounded, observer-scoped reader context for AI decisions.

Design 26 §5: a trading robot reads only a small, relevant slice of what its
own account could actually receive -- one group of currently valid visible
state, at most two groups of relevant new changes (same-source conflicts kept
together with both statements), and at most one short relevant old experience.
Everything is deterministic, offline (no LLM) and read-only; no full-history
scan and no hidden truth.

Entry point for market-bots::

    ctx = build_reader_context(
        account_id, now=now, trigger_variant_id=variant_id,
        symbols=[...], positions={...}, open_orders=[...],
        pending_variant_ids=[...], purpose="bot_reaction",
    )

The returned dict carries both the market-bot ``groups``/``materials`` shape
and the history/topic aliases (``changes``, ``bounded``, ``trigger_*``).
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Iterable, Mapping

from ifrontier.services import news_history as history
from ifrontier.services import news_lifecycle as lifecycle
from ifrontier.services import observer_history
from ifrontier.services.game_time import parse_time_utc

DEFAULT_TOKEN_BUDGET = 400
MAX_NEW_GROUPS_HARD = 2
MAX_MEMORIES_HARD = 1

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")
_NEGATION_WORDS = (
    "未", "没", "没有", "并未", "尚未", "并非", "不是", "否认", "澄清", "排除", "解除",
    "不存在", "无", "不", "not", "no", "never", "without", "denied", "denies",
    "cleared", "ruled out", "isn't", "wasn't", "didn't",
)


def estimate_tokens(text: Any) -> int:
    """Deterministic rough token estimate (~1 per CJK char, ~4 ASCII chars)."""
    raw = str(text or "")
    if not raw:
        return 0
    cjk = len(_CJK_RE.findall(raw))
    rest = len(raw) - cjk
    return int(cjk + (rest + 3) // 4)


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone().astimezone(tz=dt.tzinfo).isoformat() if dt is not None else None


def _dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        return parse_time_utc(value, name="timestamp")
    except (TypeError, ValueError):
        return None


def _stamp(value: Any) -> str:
    """Short deterministic UTC stamp for prompt lines (keeps the date)."""
    dt = _dt(value)
    if dt is None:
        return "?"
    return dt.strftime("%Y-%m-%d %H:%M:%SZ")


def _short(text: Any, limit: int = 72) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)] + "…"


def _direction_label(direction: str) -> str:
    return {
        "UP": "看涨",
        "DOWN": "看跌",
        "NEUTRAL": "中性",
        "UNKNOWN": "方向未知",
    }.get(str(direction or "").upper(), "方向未知")


def _preserves_qualifiers(original: str, kept: str) -> bool:
    """True when truncating ``original`` to ``kept`` dropped no negation/hedge."""
    lowered_orig = str(original or "").lower()
    lowered_kept = str(kept or "").lower()
    for word in _NEGATION_WORDS:
        if word in lowered_orig and word not in lowered_kept:
            return False
    return True


def _trim_material_text(text: str, max_chars: int) -> str | None:
    """Trim at a clause boundary only if no negation/uncertainty word is lost."""
    raw = str(text or "").strip()
    if len(raw) <= max_chars:
        return raw
    if max_chars < 12:
        return None
    cut = raw[:max_chars]
    for sep in ("。", "；", ";", "，", ","):
        pos = cut.rfind(sep)
        if pos >= max(12, max_chars // 2):
            candidate = cut[: pos + 1]
            if _preserves_qualifiers(raw, candidate):
                return candidate
            return None
    candidate = cut.rstrip() + "…"
    return candidate if _preserves_qualifiers(raw, candidate) else None


def _variant_text_for_prompt(material: Mapping[str, Any], max_chars: int) -> str | None:
    text = _trim_material_text(str(material.get("text") or ""), max_chars)
    if text is None:
        return None
    claim_text = str(material.get("claim_text") or "").strip()
    if claim_text and claim_text not in text:
        text = f"{text}（公开主张：{claim_text}）"
    return text


def _material_line(material: Mapping[str, Any], *, max_chars: int = 120) -> str | None:
    text = _variant_text_for_prompt(material, max_chars)
    if text is None:
        return None
    when = _stamp(material.get("delivered_at"))
    raw = str(material.get("raw_date") or "")
    tags: list[str] = []
    if material.get("stale"):
        tags.append("旧闻")
    if material.get("conflict"):
        tags.append("与同源另一说法相反")
    if material.get("is_correction"):
        tags.append("更正/改写")
    tag_text = ("，" + "、".join(tags)) if tags else ""
    raw_text = f"，原料日期 {_stamp(raw)}" if raw and _stamp(raw) != when else ""
    direction = _direction_label(str(material.get("direction") or ""))
    return f"  - {when} 收到{tag_text}{raw_text}（{direction}）：{text}"


def _group_block(group: Mapping[str, Any], *, index: int, max_chars: int = 120) -> str | None:
    """Render one change group.  A conflict group is all-or-nothing (both sides)."""
    materials = list(group.get("materials") or group.get("variants") or [])
    is_conflict = bool(group.get("is_conflict") or group.get("conflict"))
    lines: list[str] = []
    if is_conflict:
        # Keep both statements; drop only redundant non-conflicting duplicates.
        opposing = [m for m in materials if m.get("conflict")]
        chosen = opposing or materials
        # Prefer one UP + one DOWN, newest of each, then fill chronological.
        by_dir: dict[str, dict[str, Any]] = {}
        for m in chosen:
            d = str(m.get("direction") or "UNKNOWN")
            prior = by_dir.get(d)
            if prior is None or str(m.get("delivered_at") or "") >= str(prior.get("delivered_at") or ""):
                by_dir[d] = m
        chosen = list(by_dir.values()) or chosen[-2:]
        chosen.sort(key=lambda m: (str(m.get("delivered_at") or ""), str(m.get("variant_id") or "")))
    else:
        chosen = materials
    for material in chosen:
        line = _material_line(material, max_chars=max_chars)
        if line is None:
            if is_conflict:
                return None  # never split a conflict pair
            continue
        lines.append(line)
    if not lines:
        return None
    flags = []
    if is_conflict:
        flags.append("同源冲突，两种说法并存")
    if group.get("counter_evidence"):
        flags.append("含反证")
    if group.get("stale"):
        flags.append("旧闻重推")
    flag_text = ("；" + "、".join(flags)) if flags else ""
    header = (
        f"[新变化 {index}] 来源 {group.get('source_group') or group.get('card_id')}"
        f"（{group.get('topic') or ''}{flag_text}）"
    )
    return header + "\n" + "\n".join(lines)


def _memory_line(memory: Mapping[str, Any], *, max_chars: int = 96) -> str | None:
    text = str(memory.get("text") or "").strip()
    if not text:
        return None
    if len(text) > max_chars:
        trimmed = _trim_material_text(text, max_chars)
        if trimmed is None:
            return None
        text = trimmed
    at = _stamp(memory.get("at"))
    return f"[旧经历] {at}：{text}"


def _group_public(group: Mapping[str, Any]) -> dict[str, Any]:
    """Market-bot shape for one group (keeps both variants and materials)."""
    materials = list(group.get("materials") or group.get("variants") or [])
    variants = []
    for m in materials:
        variants.append(
            {
                **m,
                "visible_claim": m.get("visible_claim"),
                "claim": m.get("claim"),
                "available": bool(m.get("actionable")),
                "delivered": bool(m.get("delivered_at")),
            }
        )
    return {
        "group_id": group.get("group_id"),
        "source_group": group.get("source_group") or group.get("card_id"),
        "card_id": group.get("card_id") or group.get("source_group"),
        "topic": group.get("topic"),
        "headline": group.get("headline"),
        "symbols": list(group.get("symbols") or []),
        "is_conflict": bool(group.get("is_conflict") or group.get("conflict")),
        "conflict": bool(group.get("is_conflict") or group.get("conflict")),
        "counter_evidence": bool(group.get("counter_evidence")),
        "stale": bool(group.get("stale")),
        "has_trigger": bool(group.get("has_trigger")),
        "has_pending": bool(group.get("has_pending")),
        "latest_at": group.get("latest_at"),
        "first_at": group.get("first_at"),
        "variant_count": int(group.get("variant_count") or len(materials)),
        "new_count": int(group.get("new_count") or 0),
        "relevance": group.get("relevance") or {},
        "text": group.get("text") or "",
        "materials": variants,
        "variants": variants,
    }


def build_reader_context(
    account_id: str,
    *,
    now: datetime | str | None = None,
    trigger_variant_id: str | None = None,
    symbols: Iterable[str] | None = None,
    positions: Mapping[str, float] | None = None,
    open_orders: Iterable[Any] | None = None,
    pending_variant_ids: Iterable[str] | None = None,
    since: datetime | str | None = None,
    purpose: str | None = None,
    token_budget: int = DEFAULT_TOKEN_BUDGET,
    max_new_groups: int = MAX_NEW_GROUPS_HARD,
    max_memories: int = MAX_MEMORIES_HARD,
    change_lookback_seconds: int | None = None,
    include_memory: bool = True,
) -> dict[str, Any]:
    """Build the bounded reader context for one account at one room instant.

    Read-only, deterministic and LLM-free.  Only materials this account actually
    received or that are publicly broadcast are included; hidden truth, other
    recipients, private chat and unopened patches are never read.
    """
    account = str(account_id or "").strip()
    if not account:
        raise history.HistoryValidationError("account_id is required")
    now_dt = lifecycle.resolve_now(now)
    budget = max(32, min(4000, int(token_budget or DEFAULT_TOKEN_BUDGET)))
    group_cap = max(1, min(MAX_NEW_GROUPS_HARD, int(max_new_groups or MAX_NEW_GROUPS_HARD)))
    memory_cap = max(0, min(MAX_MEMORIES_HARD, int(max_memories)))
    symbols_list = [str(s).upper() for s in (symbols or []) if str(s or "").strip()]
    change_res = observer_history.build_change_groups(
        account,
        now=now_dt,
        since=since,
        lookback_seconds=change_lookback_seconds,
        symbols=symbols_list if symbols is not None else None,
        positions=positions,
        open_orders=open_orders,
        trigger_variant_id=trigger_variant_id,
        pending_variant_ids=pending_variant_ids,
        max_groups=group_cap,
    )
    raw_groups = change_res["groups"]
    trigger = change_res.get("trigger") or {}
    trigger_requested = bool(trigger_variant_id)
    if trigger_requested:
        trigger_available = str(trigger.get("status") or "") == "available"
        trigger_status = str(trigger.get("status") or "not_received_or_not_visible")
    else:
        trigger_available = True
        trigger_status = "not_requested"
    trigger_hidden = trigger_requested and trigger_status in {
        "not_received_or_not_visible",
        "known_but_not_selected",
    }
    if trigger_hidden:
        raw_groups = []
        change_res["changed"] = False

    groups = [_group_public(g) for g in raw_groups]
    changed = bool(groups)
    needs_model_call = bool(changed and (not trigger_requested or trigger_available))

    relevant_symbols = set(symbols_list)
    for group in groups:
        relevant_symbols.update(str(s).upper() for s in group.get("symbols") or [])
    state = history.build_current_state(
        now=now_dt, symbols=sorted(relevant_symbols) or None, limit=6
    )

    # --- bounded memory: only when there is a new change to judge ------------
    memories: list[dict[str, Any]] = []
    if changed and include_memory and memory_cap > 0:
        candidates = observer_history.build_memory_candidates(
            account,
            now=now_dt,
            symbols=sorted(relevant_symbols) or None,
            groups=raw_groups,
            limit=max(3, memory_cap + 2),
        )
        memories = [
            {
                "memory_id": c["memory_id"],
                "kind": c["kind"],
                "at": c["at"],
                "material_date": c.get("material_date"),
                "text": c["text"],
                "source": c.get("source"),
                "symbols": c.get("symbols") or [],
            }
            for c in candidates[:memory_cap]
        ]

    # --- render bounded prompt text (whole items only; conflicts stay paired) --
    state_line = f"截至 {_stamp(now_dt)} 当前可见状态：{state.get('text') or '近况不明'}"
    omitted: list[dict[str, Any]] = []
    blocks: list[str] = []
    used = 0

    if estimate_tokens(state_line) <= budget:
        blocks.append(state_line)
        used += estimate_tokens(state_line)
    else:
        fallback = f"截至 {_stamp(now_dt)} 当前可见状态：另有公开状态（超出上下文预算，略）"
        blocks.append(fallback)
        used += estimate_tokens(fallback)
        omitted.append({"reason": "current_state_too_long", "kind": "current_state"})

    remaining = budget - used
    included_group_ids: set[str] = set()
    for idx, group in enumerate(groups, start=1):
        if not changed:
            break
        block = _group_block(group, index=idx)
        if block is None:
            omitted.append({"reason": "group_too_long", "group_id": group["group_id"], "kind": "change"})
            continue
        cost = estimate_tokens(block) + 1
        if cost > remaining:
            # Try a tighter rendering while keeping both conflict sides intact.
            block = _group_block(group, index=idx, max_chars=64)
            cost = estimate_tokens(block) + 1 if block else 10**9
        if block is None or cost > remaining:
            omitted.append({"reason": "group_too_long", "group_id": group["group_id"], "kind": "change"})
            continue
        blocks.append(block)
        used += cost
        remaining = budget - used
        included_group_ids.add(group["group_id"])

    included_memory_ids: set[str] = set()
    for memory in memories:
        line = _memory_line(memory)
        if line is None:
            omitted.append({"reason": "memory_too_long", "memory_id": memory["memory_id"], "kind": "memory"})
            continue
        cost = estimate_tokens(line) + 1
        if cost > remaining:
            omitted.append({"reason": "budget", "memory_id": memory["memory_id"], "kind": "memory"})
            continue
        blocks.append(line)
        used += cost
        remaining = budget - used
        included_memory_ids.add(memory["memory_id"])

    prompt_text = "\n".join(blocks)
    tokens_used = estimate_tokens(prompt_text)
    if tokens_used > budget:
        # Only the mandatory state line can push over in pathological input.
        prompt_text = prompt_text[: max(0, len(prompt_text))]
        tokens_used = estimate_tokens(prompt_text)

    # Flat materials from groups rendered/selected.  Keep the structured
    # materials even if the textual prompt trimmed a group, so callers can
    # rebuild signals from exactly what was selected (bounded by group count).
    materials: list[dict[str, Any]] = []
    for group in groups:
        for m in group.get("materials") or []:
            material = dict(m)
            material["group_id"] = group["group_id"]
            material["included_in_text"] = group["group_id"] in included_group_ids
            material["token_estimate"] = estimate_tokens(str(material.get("text") or ""))
            materials.append(material)
    for group in groups:
        for m in group.get("materials") or []:
            if m.get("variant_id") in {x["variant_id"] for x in materials}:
                if group is groups[0] or True:
                    pass
    # Attach inclusion flags to group materials too for consistency.
    for group in groups:
        group["included_in_text"] = group["group_id"] in included_group_ids
        for m in group.get("materials") or []:
            m["included_in_text"] = group["group_id"] in included_group_ids
    for memory in memories:
        memory["included_in_text"] = memory["memory_id"] in included_memory_ids

    stats = change_res.get("stats") or {}
    bounded = {
        "max_new_groups": group_cap,
        "max_memories": memory_cap,
        "token_budget": budget,
        "tokens_used": tokens_used,
        "source_groups_considered": int(stats.get("source_groups_considered") or 0),
        "selected_groups": len(groups),
        "materials_loaded": int(stats.get("materials_loaded") or 0),
        "returned_materials": len(materials),
        "returned_memories": len(memories),
        "rows_scanned": int(stats.get("rows_scanned") or 0),
        "queries": int(stats.get("queries") or 0),
        "omitted": omitted,
        "omitted_groups": int(stats.get("omitted_groups") or 0),
        "conflict_pairs_kept": all(
            not g.get("is_conflict") or len([m for m in g.get("materials") or [] if m.get("conflict")]) >= 2
            for g in groups
        ),
    }

    return {
        "account_id": account,
        "observer": account,
        "now": _stamp(now_dt),
        "as_of": _stamp(now_dt),
        "trigger_variant_id": trigger_variant_id,
        "purpose": purpose,
        "changed": bool(changed),
        "needs_model_call": bool(needs_model_call),
        "trigger_available": bool(trigger_available),
        "trigger_status": trigger_status,
        "trigger": trigger,
        "current_state": state,
        "changes": groups,
        "groups": groups,
        "materials": materials,
        "memories": memories,
        "prompt_text": prompt_text,
        "tokens_used": tokens_used,
        "token_budget": budget,
        "bounded": bounded,
        "stats": stats,
        "window": change_res.get("window"),
        "omitted": omitted,
        "no_llm": True,
        "visibility": "OBSERVER",
    }


__all__ = ["build_reader_context", "estimate_tokens"]
