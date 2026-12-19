"""Receiver-controlled bounded reading cycles for bot attention (design 28 / M2).

Design goals
------------
* Reuse ``news_time`` tasks, ``news_flow`` receipts and the existing
  ``commonbot_scheduled`` reaction judgment; do not create a second timer or
  decision engine.
* An unsolicited private submission (stranger ``/news/forward``) is only a
  candidate.  Each bot processes at most ``IF_NEWS_ATTENTION_GROUPS_MAX``
  same-source groups per 10-30s reading cycle; the receiver controls cadence.
* Repeated copies/request keys cannot buy extra attention draws: candidates are
  grouped by source group and the cycle dedupe key is per account+bucket.
* A paid exposure or subscribed/system channel is never swallowed by an
  earlier unread private receipt: those channels are scheduled directly by
  ``news_flow_queue``; this module only handles candidates.
* The candidate query is bounded (recent unread receipts only, index-backed);
  no per-message model calls and no per-second full-history scan.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence
from uuid import NAMESPACE_URL, uuid5

from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_flow as flow_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services import news_time
from ifrontier.services.game_time import parse_time_utc
from ifrontier.services.news_channel_policy import (
    TIER_CANDIDATE,
    classify_delivery,
)
from ifrontier.services.news_evidence_primitives import normalize_identity

_LOG = logging.getLogger(__name__)

KIND_ATTENTION_CYCLE = "NEWS_ATTENTION_CYCLE"

ENV_ENABLED = "IF_NEWS_ATTENTION_ENABLED"
ENV_CYCLE_MIN = "IF_NEWS_ATTENTION_CYCLE_MIN"
ENV_CYCLE_MAX = "IF_NEWS_ATTENTION_CYCLE_MAX"
ENV_GROUPS_MIN = "IF_NEWS_ATTENTION_GROUPS_MIN"
ENV_GROUPS_MAX = "IF_NEWS_ATTENTION_GROUPS_MAX"
ENV_CANDIDATE_LIMIT = "IF_NEWS_ATTENTION_CANDIDATE_LIMIT"

DEFAULT_CYCLE_MIN = 10
DEFAULT_CYCLE_MAX = 30
DEFAULT_GROUPS_MIN = 1
DEFAULT_GROUPS_MAX = 3
DEFAULT_CANDIDATE_LIMIT = 200


def _env_int(name: str, default: int, *, minimum: int = 0, maximum: int = 100_000) -> int:
    import os

    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return int(default)
    try:
        value = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return int(default)
    return max(minimum, min(maximum, value))


def attention_enabled() -> bool:
    import os

    raw = os.getenv(ENV_ENABLED)
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def cycle_bounds() -> tuple[int, int]:
    low = _env_int(ENV_CYCLE_MIN, DEFAULT_CYCLE_MIN, minimum=1)
    high = _env_int(ENV_CYCLE_MAX, DEFAULT_CYCLE_MAX, minimum=low)
    return low, high


def groups_bounds() -> tuple[int, int]:
    low = _env_int(ENV_GROUPS_MIN, DEFAULT_GROUPS_MIN, minimum=1, maximum=8)
    high = _env_int(ENV_GROUPS_MAX, DEFAULT_GROUPS_MAX, minimum=low, maximum=8)
    return low, high


def candidate_limit() -> int:
    return _env_int(ENV_CANDIDATE_LIMIT, DEFAULT_CANDIDATE_LIMIT, minimum=1, maximum=2000)


def cycle_bucket(now: datetime) -> int:
    low, _ = cycle_bounds()
    return int(now.timestamp()) // max(1, low)


def _stable_unit(*parts: Any) -> float:
    raw = "|".join(str(p) for p in parts).encode("utf-8")
    digest = hashlib.sha256(raw).digest()
    return int.from_bytes(digest[:8], "big") / float(2**64 - 1)


def sample_cycle_delay(account_id: str, bucket: int) -> int:
    low, high = cycle_bounds()
    if high <= low:
        return low
    unit = _stable_unit("attention-cycle", account_id, bucket)
    return low + int(unit * (high - low + 1)) % (high - low + 1)


def _parse_now(now: Any) -> datetime:
    if now is None:
        from ifrontier.services.game_time import economic_now

        return economic_now()
    if isinstance(now, datetime):
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    return parse_time_utc(now, name="now")


def _resolve_runner() -> Any:
    try:
        from ifrontier.services import news_propagation

        runner = news_propagation._resolve_reaction_runner()
        if runner is not None:
            return runner
    except Exception:  # noqa: BLE001
        pass
    try:
        from ifrontier.app.room_engine import room_manager
        from ifrontier.infra.sqlite.db import room_id_var

        engine = room_manager.get_room_engine(str(room_id_var.get() or "default"))
        if engine is not None:
            return getattr(engine, "commonbot_emergency_runner", None)
    except Exception:  # noqa: BLE001
        return None
    return None


def _pending_cycle_for(
    account_id: str, *, exclude_task_id: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    try:
        rows = news_time.list_tasks(
            kind=KIND_ATTENTION_CYCLE,
            status=("PENDING", "CLAIMED"),
            limit=500,
        )
    except Exception:  # noqa: BLE001
        return None
    for row in rows:
        if exclude_task_id and str(row.get("task_id") or "") == str(exclude_task_id):
            continue
        payload = row.get("payload") or {}
        if normalize_identity(payload.get("account_id") or row.get("target_id")) == account_id:
            return row
    return None


def note_candidate(account_id: str, *, now: Any = None, reason: str = "private_candidate") -> Optional[Dict[str, Any]]:
    """Enqueue at most one bounded reading cycle for an unread private candidate."""
    if not attention_enabled():
        return None
    if not news_time.is_timed_mode():
        return None
    account = normalize_identity(account_id)
    if not account:
        return None
    # Only machine recipients use the bounded reading-cycle scheduler.  A
    # human recipient simply sees the private submission in their inbox and
    # decides when to open it; we never enqueue bot cycles for people.
    if not account.startswith(("bot:", "commonbot:", "mm:")):
        return None
    now_dt = _parse_now(now)
    bucket = cycle_bucket(now_dt)
    dedupe = f"attention:cycle:{account}:{bucket}"
    flow_db.ensure_schema()
    try:
        if _pending_cycle_for(account) is not None:
            return None
        existing = news_time.get_task_by_dedupe(dedupe)
        if existing is not None:
            return None
        delay = sample_cycle_delay(account, bucket)
        task, _created = news_time.enqueue_task(
            kind=KIND_ATTENTION_CYCLE,
            dedupe_key=dedupe,
            due_at=now_dt + timedelta(seconds=delay),
            delay_seconds=delay,
            payload={
                "account_id": account,
                "cycle_bucket": bucket,
                "cycle_delay_seconds": delay,
                "reason": str(reason or ""),
            },
            now=now_dt,
            target_id=account,
            actor_id=account,
        )
        return task
    except Exception:  # noqa: BLE001
        _LOG.exception("news_attention: failed to enqueue reading cycle for %s", account)
        return None


def _load_candidates(account_id: str, *, limit: int) -> List[Dict[str, Any]]:
    """Bounded unread receipt candidates for one account (indexed by user)."""
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT r.user_id, r.variant_id, r.source_group, r.first_delivery_id, "
            "r.first_delivered_at, r.first_exposure_kind, r.first_read_at, r.first_judged_at, "
            "d.delivery_id, d.from_actor_id, d.delivery_reason, d.delivered_at, "
            "n.card_id, n.symbols_json "
            "FROM news_receipt_ledger r "
            "JOIN news_deliveries d ON d.delivery_id = r.first_delivery_id "
            "JOIN news n ON n.variant_id = r.variant_id "
            "WHERE r.user_id = ? AND r.first_read_at IS NULL AND r.first_judged_at IS NULL "
            "ORDER BY r.first_delivered_at ASC, r.variant_id ASC LIMIT ?",
            (account_id, int(limit)),
        ).fetchall()
    except Exception:  # noqa: BLE001 - old room/schema mismatch -> no candidates
        return []
    candidates: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        try:
            symbols = json.loads(item.get("symbols_json") or "[]")
        except (TypeError, ValueError):
            symbols = []
        item["symbols"] = [str(s) for s in symbols if s] if isinstance(symbols, list) else []
        decision = classify_delivery(
            delivery_reason=item.get("delivery_reason"),
            from_actor=item.get("from_actor_id"),
            to_player=account_id,
            variant_id=item.get("variant_id"),
        )
        if decision.tier != TIER_CANDIDATE or not decision.reading_candidate:
            continue
        item["decision"] = decision.as_dict()
        candidates.append(item)
    return candidates


def _account_risk_symbols(account_id: str) -> set[str]:
    """Visible symbols relevant to this account (positions + open orders)."""
    conn = get_connection()
    symbols: set[str] = set()
    for sql in (
        "SELECT symbol FROM positions WHERE account_id = ? AND quantity > 0 LIMIT 200",
        "SELECT symbol FROM orders WHERE account_id = ? AND status IN ('OPEN','PARTIAL_FILLED') LIMIT 200",
    ):
        try:
            rows = conn.execute(sql, (account_id,)).fetchall()
        except Exception:  # noqa: BLE001
            continue
        symbols.update(str(r[0]) for r in rows if r[0])
    return symbols


def _group_candidates(candidates: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for item in candidates:
        key = str(item.get("source_group") or item.get("card_id") or item.get("variant_id") or "")
        if not key:
            continue
        groups.setdefault(key, []).append(item)
    out: List[Dict[str, Any]] = []
    for source_group, items in groups.items():
        ordered = sorted(
            items,
            key=lambda r: (str(r.get("first_delivered_at") or ""), str(r.get("variant_id") or "")),
        )
        out.append(
            {
                "source_group": source_group,
                "candidates": ordered,
                "first_at": ordered[0].get("first_delivered_at") if ordered else "",
            }
        )
    return out


def _select_groups(account_id: str, bucket: int, groups: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    low, high = groups_bounds()
    risk_symbols = _account_risk_symbols(account_id)

    def _important(group: Mapping[str, Any]) -> bool:
        if not risk_symbols:
            return False
        for item in group.get("candidates") or []:
            if set(item.get("symbols") or []) & risk_symbols:
                return True
        return False

    def _sort_key(group: Mapping[str, Any]) -> tuple[int, float, str]:
        key = str(group.get("source_group") or "")
        return (
            0 if _important(group) else 1,
            _stable_unit("attention-pick", account_id, bucket, key),
            key,
        )

    ordered = sorted(groups, key=_sort_key)
    take = min(len(ordered), max(low, min(high, len(ordered))))
    return ordered[:take]


def _delivery_event_for(row: Mapping[str, Any], *, now_dt: datetime) -> EventEnvelopeJson:
    delivery_id = str(row.get("delivery_id") or row.get("first_delivery_id") or "")
    delivered_raw = row.get("delivered_at") or row.get("first_delivered_at")
    delivered_at = _parse_now(delivered_raw if delivered_raw else now_dt)
    return EventEnvelopeJson(
        event_id=uuid5(NAMESPACE_URL, f"ifrontier:attention-delivery:{delivery_id}"),
        event_type=str(EventType.NEWS_DELIVERED),
        occurred_at=delivered_at,
        correlation_id=None,
        causation_id=None,
        actor={"user_id": str(row.get("from_actor_id") or "")},
        payload={
            "delivery_id": delivery_id,
            "variant_id": str(row.get("variant_id") or ""),
            "to_player_id": str(row.get("user_id") or ""),
            "from_actor_id": str(row.get("from_actor_id") or ""),
            "delivery_reason": str(row.get("delivery_reason") or ""),
            "visibility_level": "NORMAL",
            "delivered_at": delivered_at.isoformat(),
        },
    )


def _mark_group_read(account_id: str, variants: Iterable[str], now_dt: datetime) -> List[str]:
    newly: List[str] = []
    for variant in variants:
        try:
            changed = flow_db.mark_read(account_id, str(variant), now_dt.isoformat())
            if changed:
                newly.append(str(variant))
        except Exception:  # noqa: BLE001
            continue
    return newly


def _ensure_natural_after_read(account_id: str, variants: Iterable[str], now_dt: datetime) -> None:
    try:
        from ifrontier.services import news_flow_natural

        hook = getattr(news_flow_natural, "ensure_natural_after_read", None)
        if callable(hook):
            hook(account_id, list(variants), now=now_dt)
    except Exception:  # noqa: BLE001
        _LOG.debug("news_attention: natural-after-read hook unavailable", exc_info=True)


def handle_attention_cycle(task: Mapping[str, Any], now: Any = None) -> Dict[str, Any]:
    """Time-core handler for ``NEWS_ATTENTION_CYCLE``."""
    now_dt = _parse_now(now)
    payload = dict(task.get("payload") or {}) if isinstance(task, Mapping) else {}
    task_id = str(task.get("task_id") or "")
    account = normalize_identity(payload.get("account_id") or task.get("target_id"))
    base = {"account_id": account, "cycle_bucket": payload.get("cycle_bucket"), "decided_at": now_dt.isoformat()}
    if not account or not attention_enabled():
        return {**base, "status": "DONE", "outcome": "SKIPPED_ATTENTION_DISABLED"}
    runner = _resolve_runner()
    if runner is None:
        return {**base, "status": "DONE", "outcome": "SKIPPED_NO_RUNNER"}
    if not any(getattr(c, "account_id", None) == account for c in getattr(runner, "_cohorts", [])):
        return {**base, "status": "DONE", "outcome": "SKIPPED_NON_BOT_ACCOUNT"}
    flow_db.ensure_schema()
    limit = candidate_limit()
    candidates = _load_candidates(account, limit=limit)
    if not candidates:
        return {**base, "status": "DONE", "outcome": "NO_CANDIDATES", "read_variants": [], "scheduled": []}
    bucket = int(payload.get("cycle_bucket") or cycle_bucket(now_dt))
    groups = _group_candidates(candidates)
    selected = _select_groups(account, bucket, groups)
    scheduled: List[Dict[str, Any]] = []
    read_variants: List[str] = []
    for group in selected:
        rows = list(group.get("candidates") or [])
        if not rows:
            continue
        trigger = rows[0]
        event = _delivery_event_for(trigger, now_dt=now_dt)
        try:
            task_row = news_time.schedule_delivery_reaction(runner, delivery_event=event, now=now_dt)
            scheduled.append(
                {
                    "source_group": group.get("source_group"),
                    "trigger_variant_id": trigger.get("variant_id"),
                    "task_id": (task_row or {}).get("task_id") if isinstance(task_row, dict) else None,
                    "due_at": (task_row or {}).get("due_at") if isinstance(task_row, dict) else None,
                }
            )
        except Exception:  # noqa: BLE001
            _LOG.exception("news_attention: failed to schedule reaction from reading cycle")
            continue
        try:
            group_variants = [
                str(r.get("variant_id") or "")
                for r in get_connection().execute(
                    "SELECT variant_id FROM news_receipt_ledger WHERE user_id = ? AND source_group = ? "
                    "ORDER BY first_delivered_at ASC, variant_id ASC LIMIT 20",
                    (account, str(group.get("source_group") or "")),
                ).fetchall()
                if r[0]
            ]
        except Exception:  # noqa: BLE001
            group_variants = [str(r.get("variant_id") or "") for r in rows]
        marked = _mark_group_read(account, group_variants or [str(trigger.get("variant_id") or "")], now_dt)
        read_variants.extend(marked)
        _ensure_natural_after_read(account, marked, now_dt)

    # If more unread candidates remain, schedule one next bounded cycle.
    remaining = _load_candidates(account, limit=min(limit, 50))
    next_task = None
    if remaining:
        next_task = _schedule_next_cycle(
            account, now_dt, bucket, exclude_task_id=task_id
        )
    return {
        **base,
        "status": "DONE",
        "outcome": "READ_CYCLE",
        "candidate_count": len(candidates),
        "selected_groups": [str(g.get("source_group") or "") for g in selected],
        "read_variants": read_variants,
        "scheduled": scheduled,
        "remaining_candidates": len(remaining),
        "next_cycle_task_id": (next_task or {}).get("task_id") if isinstance(next_task, dict) else None,
        "runner": getattr(runner, "__class__", type(runner)).__name__,
    }


def _schedule_next_cycle(
    account_id: str,
    now_dt: datetime,
    current_bucket: int,
    *,
    exclude_task_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if _pending_cycle_for(account_id, exclude_task_id=exclude_task_id) is not None:
        return None
    next_bucket = max(cycle_bucket(now_dt), current_bucket) + 1
    dedupe = f"attention:cycle:{account_id}:{next_bucket}"
    if news_time.get_task_by_dedupe(dedupe) is not None:
        return None
    delay = max(1, sample_cycle_delay(account_id, next_bucket))
    try:
        task, _created = news_time.enqueue_task(
            kind=KIND_ATTENTION_CYCLE,
            dedupe_key=dedupe,
            due_at=now_dt + timedelta(seconds=delay),
            delay_seconds=delay,
            payload={
                "account_id": account_id,
                "cycle_bucket": next_bucket,
                "cycle_delay_seconds": delay,
                "reason": "remaining_candidates",
            },
            now=now_dt,
            target_id=account_id,
            actor_id=account_id,
        )
        return task
    except Exception:  # noqa: BLE001
        _LOG.exception("news_attention: failed to schedule next cycle")
        return None


TIME_TASK_HANDLERS = {KIND_ATTENTION_CYCLE: handle_attention_cycle}


__all__ = [
    "ENV_CANDIDATE_LIMIT",
    "ENV_CYCLE_MAX",
    "ENV_CYCLE_MIN",
    "ENV_ENABLED",
    "ENV_GROUPS_MAX",
    "ENV_GROUPS_MIN",
    "KIND_ATTENTION_CYCLE",
    "TIME_TASK_HANDLERS",
    "attention_enabled",
    "candidate_limit",
    "cycle_bounds",
    "cycle_bucket",
    "groups_bounds",
    "handle_attention_cycle",
    "note_candidate",
    "sample_cycle_delay",
]
