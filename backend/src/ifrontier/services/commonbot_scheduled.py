"""M1 timed bot-reaction state, scheduling specs, cancel/replace and trace.

Split out of ``commonbot_materials`` / ``commonbot_emergency`` so the timed
handler can read only an account's actually-received materials while the
legacy trigger/execution methods stay in ``commonbot_emergency``.  The
deterministic event-row state is O(1) by event id; no history scan is done.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence
from uuid import UUID, uuid4, uuid5

from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.infra.sqlite.orders import cancel_order, list_open_orders_by_account
from ifrontier.services.commonbot_materials import (
    _env_float,
    _material_source_group,
    _visible_material_trace,
    attention_draw,
    parse_time,
    reaction_delay_for_cohort,
)

_log = logging.getLogger(__name__)

REACTION_STATE_EVENT_TYPE = "news.bot.reaction_state"
_REACTION_STATE_NS = UUID("b5b6f7e8-3c4d-5e6f-8a9b-0c1d2e3f4a5b")
_STATE_MAX_COVERED = 128
_GROUP_STATE_MAX_COVERED = 64


def material_fingerprint(materials: Sequence[Mapping[str, Any]]) -> str:
    """Stable fingerprint of exactly the visible material used in a decision."""

    parts: List[str] = []
    for m in sorted(materials, key=lambda x: str(x.get("variant_id") or "")):
        claim = m.get("visible_claim")
        if claim is None:
            claim = m.get("claim")
        claim_json = json.dumps(claim or {}, ensure_ascii=False, sort_keys=True, default=str)
        parts.append(
            "|".join(
                [
                    str(m.get("variant_id") or ""),
                    str(_material_source_group(m)),
                    str(m.get("kind") or ""),
                    str(m.get("author_id") or ""),
                    str(m.get("mutation_depth") or 0),
                    hashlib.sha256(str(m.get("text") or "").encode("utf-8")).hexdigest()[:16],
                    hashlib.sha256(claim_json.encode("utf-8")).hexdigest()[:16],
                ]
            )
        )
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:32]


def _reaction_state_event_id(kind: str, account_id: str, source_group: str = "") -> UUID:
    if kind == "account":
        return uuid5(_REACTION_STATE_NS, f"bot-reaction-state:account:{account_id}")
    return uuid5(_REACTION_STATE_NS, f"bot-reaction-state:group:{account_id}:{source_group}")


def _read_state_payload(event_id: UUID) -> Dict[str, Any]:
    try:
        from ifrontier.infra.sqlite.db import get_connection

        row = get_connection().execute(
            "SELECT payload_json FROM events WHERE event_id = ?", (str(event_id),)
        ).fetchone()
        if row is None:
            return {}
        payload = json.loads(row["payload_json"] or "{}")
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def load_reaction_state(*, account_id: str, source_group: str = "") -> Dict[str, Any]:
    """O(1) read of the account/group decision coverage + fingerprint."""

    return {
        "account": _read_state_payload(_reaction_state_event_id("account", account_id)),
        "group": _read_state_payload(
            _reaction_state_event_id("group", account_id, str(source_group or ""))
        ),
    }


def state_covered_variant_ids(state: Mapping[str, Any]) -> set[str]:
    return {str(v) for v in (state.get("covered_variant_ids") or []) if v}


def write_reaction_state(
    event_store: Any,
    *,
    account_id: str,
    source_group: str,
    now: datetime,
    material_fingerprint_value: str,
    covered_variant_ids: Sequence[str],
    trigger_variant_id: str,
    task_id: str,
    trigger_kind: str,
    outcome: str,
    decision_id: str,
    extra: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Upsert deterministic state event rows (idempotent, O(1) by event_id)."""

    now_dt = parse_time(now)
    existing = load_reaction_state(account_id=account_id, source_group=source_group)
    account_state = dict(existing.get("account") or {})
    group_state = dict(existing.get("group") or {})

    def _merge(old: Any, new: Sequence[str], cap: int) -> List[str]:
        ordered: List[str] = []
        for item in list(old or []) + list(new):
            s = str(item)
            if s and s not in ordered:
                ordered.append(s)
        return ordered[-cap:]

    covered = _merge(account_state.get("covered_variant_ids"), covered_variant_ids, _STATE_MAX_COVERED)
    group_covered = _merge(
        group_state.get("covered_variant_ids"), covered_variant_ids, _GROUP_STATE_MAX_COVERED
    )
    decision_record = {
        "decision_id": decision_id,
        "task_id": task_id,
        "trigger_variant_id": trigger_variant_id,
        "trigger_kind": trigger_kind,
        "source_group": source_group,
        "material_fingerprint": material_fingerprint_value,
        "covered_variant_ids": [str(v) for v in covered_variant_ids],
        "decided_at": now_dt.isoformat(),
        "outcome": outcome,
    }
    account_payload = {
        "schema": 1,
        "kind": "account",
        "account_id": account_id,
        "updated_at": now_dt.isoformat(),
        "covered_variant_ids": covered,
        "last_fingerprint": material_fingerprint_value,
        "last_source_group": source_group,
        "last_trigger_variant_id": trigger_variant_id,
        "last_task_id": task_id,
        "last_decision": decision_record,
        "decision_count": int(account_state.get("decision_count") or 0) + 1,
        "recent_decisions": (
            list(account_state.get("recent_decisions") or [])[-7:] + [decision_record]
        ),
        "extra": dict(extra or {}),
    }
    group_payload = {
        "schema": 1,
        "kind": "group",
        "account_id": account_id,
        "source_group": source_group,
        "updated_at": now_dt.isoformat(),
        "covered_variant_ids": group_covered,
        "last_fingerprint": material_fingerprint_value,
        "last_trigger_variant_id": trigger_variant_id,
        "last_task_id": task_id,
        "last_decision": decision_record,
        "decision_count": int(group_state.get("decision_count") or 0) + 1,
    }
    for payload, kind in ((account_payload, "account"), (group_payload, "group")):
        event = EventEnvelopeJson(
            event_id=_reaction_state_event_id(kind, account_id, source_group),
            event_type=REACTION_STATE_EVENT_TYPE,
            occurred_at=now_dt,
            correlation_id=None,
            causation_id=None,
            actor={"agent_id": "commonbot-scheduler"},
            payload=payload,
        )
        event_store.append(event)
    return {"account": account_payload, "group": group_payload}


def market_phase_at(now: datetime, *, cfg: Any = None) -> Any:
    """Room-clock market phase at ``now`` (holidays only, same as market_session)."""

    from ifrontier.services.game_time import is_holiday, load_game_time_config_from_env
    from ifrontier.services.market_session import MarketPhase

    now_dt = parse_time(now)
    try:
        cfg_obj = cfg or load_game_time_config_from_env()
    except Exception:
        return MarketPhase.TRADING
    if not cfg_obj.enabled:
        return MarketPhase.TRADING
    try:
        epoch = cfg_obj.epoch_utc
        if epoch.tzinfo is None:
            epoch = epoch.replace(tzinfo=timezone.utc)
        seconds_per_day = max(1, int(cfg_obj.seconds_per_game_day))
        day = max(0, int((now_dt - epoch).total_seconds() // seconds_per_day))
        return MarketPhase.HOLIDAY if is_holiday(cfg=cfg_obj, day_index=day) else MarketPhase.TRADING
    except Exception:
        return MarketPhase.TRADING


def next_market_open(now: datetime, *, cfg: Any = None) -> datetime:
    """Next non-holiday trading instant; the market is open all non-holiday day."""

    from ifrontier.services.game_time import is_holiday, load_game_time_config_from_env
    from ifrontier.services.market_session import MarketPhase

    now_dt = parse_time(now)
    try:
        cfg_obj = cfg or load_game_time_config_from_env()
    except Exception:
        return now_dt
    if market_phase_at(now_dt, cfg=cfg_obj) == MarketPhase.TRADING:
        return now_dt
    try:
        epoch = cfg_obj.epoch_utc
        if epoch.tzinfo is None:
            epoch = epoch.replace(tzinfo=timezone.utc)
        seconds_per_day = max(1, int(cfg_obj.seconds_per_game_day))
        day = max(0, int((now_dt - epoch).total_seconds() // seconds_per_day))
        for candidate in range(day, day + 400):
            if not is_holiday(cfg=cfg_obj, day_index=candidate):
                return (epoch + timedelta(seconds=candidate * seconds_per_day)).astimezone(timezone.utc)
    except Exception:
        return now_dt
    return now_dt


def cancel_open_orders_for_symbols(account_id: str, symbols: Iterable[str]) -> List[Dict[str, Any]]:
    """Real cancel of resting LIMIT orders for this account on visible symbols."""

    cancelled: List[Dict[str, Any]] = []
    wanted = sorted({str(s).upper() for s in symbols if s})
    for symbol in wanted:
        try:
            orders = list_open_orders_by_account(account_id, symbol=symbol, limit=50)
        except Exception:
            orders = []
        for order in orders:
            account = getattr(order, "account_id", account_id)
            order_id = str(getattr(order, "order_id", "") or "")
            if not order_id:
                continue
            try:
                ok = bool(cancel_order(order_id=order_id, account_id=account))
            except Exception:
                ok = False
            if ok:
                cancelled.append(
                    {
                        "order_id": order_id,
                        "symbol": str(getattr(order, "symbol", symbol) or symbol),
                        "side": str(getattr(order, "side", "") or ""),
                        "price": float(getattr(order, "price", 0.0) or 0.0),
                        "quantity_remaining": float(
                            getattr(order, "quantity_remaining", 0.0) or 0.0
                        ),
                        "status": "CANCELLED",
                        "action": "CANCEL",
                        "reason": "REPLACED_BY_NEW_DECISION",
                    }
                )
    return cancelled


def reaction_task_expires_at(now: datetime) -> Optional[str]:
    """Task action deadline: disabled by default (0/None), never ``now+0``."""

    seconds = _env_float("IF_NEWS_REACTION_EXPIRY_SECONDS", 0.0)
    if seconds <= 0:
        return None
    return (parse_time(now) + timedelta(seconds=seconds)).isoformat()


def open_orders_brief(account_id: str, symbols: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    try:
        orders = list_open_orders_by_account(account_id, limit=50)
    except Exception:
        return out
    wanted = {str(s).upper() for s in (symbols or []) if s}
    for order in orders:
        symbol = str(getattr(order, "symbol", "") or "")
        if wanted and symbol.upper() not in wanted:
            continue
        out.append(
            {
                "order_id": str(getattr(order, "order_id", "") or ""),
                "symbol": symbol,
                "side": str(getattr(order, "side", "") or ""),
                "price": float(getattr(order, "price", 0.0) or 0.0),
                "quantity_remaining": float(
                    getattr(order, "quantity_remaining", 0.0) or 0.0
                ),
                "status": str(getattr(order, "status", "") or ""),
            }
        )
    return out


def _task_correlation(task: Any, payload: Mapping[str, Any]) -> UUID:
    raw = payload.get("correlation_id")
    if not raw and isinstance(task, Mapping):
        raw = task.get("correlation_id")
    elif not raw:
        raw = getattr(task, "correlation_id", None)
    if raw:
        try:
            return UUID(str(raw))
        except Exception:
            pass
    return uuid4()


def _event_to_dict(event: Any) -> Optional[Dict[str, Any]]:
    if isinstance(event, Mapping):
        try:
            return json.loads(json.dumps(dict(event), ensure_ascii=False, default=str))
        except Exception:
            return None
    dump = getattr(event, "model_dump", None)
    if callable(dump):
        try:
            return dump(mode="json")
        except Exception:
            try:
                return json.loads(json.dumps(dump(), ensure_ascii=False, default=str))
            except Exception:
                return None
    return None


def schedule_broadcast_reactions(
    runner: Any,
    *,
    broadcast_event: EventEnvelopeJson,
    now: Optional[datetime] = None,
    force: bool = False,
) -> List[Dict[str, Any]]:
    from ifrontier.services.game_time import economic_now

    now_dt = parse_time(now if now is not None else economic_now())
    payload = broadcast_event.payload or {}
    variant_id = str(payload.get("variant_id") or "")
    if not variant_id:
        return []
    channel = str(payload.get("channel") or "")
    event_id = str(getattr(broadcast_event, "event_id", "") or "")
    corr = getattr(broadcast_event, "correlation_id", None)
    try:
        variant_ctx = runner._load_variant_context(variant_id)
    except Exception:
        variant_ctx = {}
    source_group = str(
        (variant_ctx or {}).get("source_id") or (variant_ctx or {}).get("card_id") or ""
    )
    card_id = source_group
    expires = reaction_task_expires_at(now_dt)
    specs: List[Dict[str, Any]] = []
    for cohort in runner._cohorts:
        attention = attention_draw(
            variant_id=variant_id,
            event_id=event_id,
            cohort_id=cohort.cohort_id,
            force=bool(force),
            channel=channel,
            trigger_kind="broadcast",
        )
        delay = reaction_delay_for_cohort(
            cohort,
            kind="NEWS_REACTION_BOT_BROADCAST",
            variant_id=variant_id,
            account_id=cohort.account_id,
            source_group=source_group,
            correlation_id=str(corr or ""),
            trigger_event_id=event_id,
        )
        if not attention["attention"]:
            delay_seconds = 0.0
        else:
            delay_seconds = float(delay["delay_seconds"])
        trigger_event = {
            "event_id": event_id,
            "event_type": str(getattr(broadcast_event.event_type, "value", broadcast_event.event_type)),
            "occurred_at": str(getattr(broadcast_event, "occurred_at", "") or ""),
            "channel": channel,
        }
        spec_payload = {
            "trigger_kind": "broadcast",
            "trigger_event": trigger_event,
            "trigger_event_type": trigger_event["event_type"],
            "trigger_event_id": event_id,
            "broadcast_event_id": event_id,
            "channel": channel,
            "force": bool(force),
            "variant_id": variant_id,
            "card_id": card_id,
            "source_group": source_group,
            "cohort_id": cohort.cohort_id,
            "bot_id": cohort.bot_id,
            "account_id": cohort.account_id,
            "correlation_id": str(corr) if corr else "",
            "attention": bool(attention["attention"]),
            "attention_roll": float(attention["roll"]),
            "attention_probability": float(attention["probability"]),
            "attention_reason": attention["reason"],
            "delay_seconds": delay_seconds,
            "slow": bool(delay["slow"]),
            "delay_roll": float(delay["roll"]),
            "delay_min_seconds": float(delay["min_seconds"]),
            "delay_max_seconds": float(delay["max_seconds"]),
            "schedule_seed": int(delay["seed"]),
            "timing_mode": delay["timing_mode"],
            "scheduled_at": now_dt.isoformat(),
        }
        specs.append(
            {
                "kind": "NEWS_REACTION_BOT_BROADCAST",
                "dedupe_key": f"reaction:bot:broadcast:{variant_id}:{cohort.cohort_id}",
                "delay_seconds": delay_seconds,
                "due_at": (now_dt + timedelta(seconds=delay_seconds)).isoformat(),
                "slow": bool(delay["slow"]),
                "seed": int(delay["seed"]),
                "expires_at": expires,
                "variant_id": variant_id,
                "card_id": card_id,
                "source_group": source_group,
                "cohort_id": cohort.cohort_id,
                "target_id": cohort.account_id,
                "correlation_id": str(corr) if corr else None,
                "actor_id": "system",
                "payload": spec_payload,
            }
        )
    return specs


def schedule_delivery_reaction(
    runner: Any,
    *,
    delivery_event: EventEnvelopeJson,
    now: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    from ifrontier.services.game_time import economic_now

    now_dt = parse_time(now if now is not None else economic_now())
    payload = delivery_event.payload or {}
    to_player_id = str(payload.get("to_player_id") or "")
    variant_id = str(payload.get("variant_id") or "")
    cohort = next((c for c in runner._cohorts if c.account_id == to_player_id), None)
    if cohort is None or not variant_id:
        return None
    event_id = str(getattr(delivery_event, "event_id", "") or "")
    corr = getattr(delivery_event, "correlation_id", None)
    try:
        variant_ctx = runner._load_variant_context(variant_id)
    except Exception:
        variant_ctx = {}
    source_group = str(
        (variant_ctx or {}).get("source_id") or (variant_ctx or {}).get("card_id") or ""
    )
    card_id = source_group
    attention = attention_draw(
        variant_id=variant_id,
        event_id=event_id,
        cohort_id=cohort.cohort_id,
        force=False,
        channel="",
        trigger_kind="delivery",
    )
    delay = reaction_delay_for_cohort(
        cohort,
        kind="NEWS_REACTION_BOT_DELIVERY",
        variant_id=variant_id,
        account_id=to_player_id,
        source_group=source_group,
        correlation_id=str(corr or ""),
        trigger_event_id=event_id,
    )
    delay_seconds = float(delay["delay_seconds"])
    expires = reaction_task_expires_at(now_dt)
    trigger_event = {
        "event_id": event_id,
        "event_type": str(getattr(delivery_event.event_type, "value", delivery_event.event_type)),
        "occurred_at": str(getattr(delivery_event, "occurred_at", "") or ""),
    }
    spec_payload = {
        "trigger_kind": "delivery",
        "trigger_event": trigger_event,
        "trigger_event_type": trigger_event["event_type"],
        "trigger_event_id": event_id,
        "delivery_id": str(payload.get("delivery_id") or ""),
        "from_actor_id": str(payload.get("from_actor_id") or ""),
        "delivery_reason": str(payload.get("delivery_reason") or ""),
        "force": False,
        "variant_id": variant_id,
        "card_id": card_id,
        "source_group": source_group,
        "cohort_id": cohort.cohort_id,
        "bot_id": cohort.bot_id,
        "account_id": to_player_id,
        "correlation_id": str(corr) if corr else "",
        "attention": True,
        "attention_roll": 0.0,
        "attention_probability": 1.0,
        "attention_reason": "direct_delivery",
        "delay_seconds": delay_seconds,
        "slow": bool(delay["slow"]),
        "delay_roll": float(delay["roll"]),
        "delay_min_seconds": float(delay["min_seconds"]),
        "delay_max_seconds": float(delay["max_seconds"]),
        "schedule_seed": int(delay["seed"]),
        "timing_mode": delay["timing_mode"],
        "scheduled_at": now_dt.isoformat(),
    }
    return {
        "kind": "NEWS_REACTION_BOT_DELIVERY",
        "dedupe_key": f"reaction:bot:delivery:{variant_id}:{to_player_id}",
        "delay_seconds": delay_seconds,
        "due_at": (now_dt + timedelta(seconds=delay_seconds)).isoformat(),
        "slow": bool(delay["slow"]),
        "seed": int(delay["seed"]),
        "expires_at": expires,
        "variant_id": variant_id,
        "card_id": card_id,
        "source_group": source_group,
        "cohort_id": cohort.cohort_id,
        "target_id": to_player_id,
        "correlation_id": str(corr) if corr else None,
        "actor_id": "system",
        "payload": spec_payload,
    }


def record_trader_trace(
    runner: Any,
    *,
    cohort: Any,
    reader: Any,
    ctx: Any,
    variant_id: str,
    trigger_kind: str,
    trigger_payload: Dict[str, Any],
    market_phase: Any,
    force: bool,
    now: datetime,
    guidance_info: Dict[str, Any],
    guided_applied: bool,
    judged: List[Dict[str, Any]],
    orders: List[Dict[str, Any]],
    fills: List[Dict[str, Any]],
    failures: List[Dict[str, Any]],
    outcome: str,
    cancelled_orders: Optional[List[Dict[str, Any]]] = None,
    scheduled_meta: Optional[Dict[str, Any]] = None,
) -> None:
    try:
        from ifrontier.services import market_reaction_trace as trace
        from ifrontier.services import system_guidance as guidance
        from ifrontier.services.commonbot_emergency import (
            _cohort_persona,
            _reader_visible_material,
        )

        materials: List[Dict[str, Any]] = [
            {"type": "visible_news", **_reader_visible_material(reader)},
            {
                "type": "market_quotes",
                "phase": market_phase.value,
                "quotes": ctx.trends.market_quotes,
            },
            {
                "type": "recent_inbox_visible",
                "items": list(ctx.recent_news_items or [])[:5],
            },
        ]
        if scheduled_meta:
            try:
                groups = []
                for group in scheduled_meta.get("groups") or []:
                    groups.append(
                        {
                            "source_group": group.get("source_group") or "",
                            "is_conflict": bool(group.get("is_conflict")),
                            "materials": [
                                _visible_material_trace(m)
                                for m in (group.get("materials") or [])
                            ],
                        }
                    )
                materials.append(
                    {
                        "type": "reader_context",
                        "source": scheduled_meta.get("context_source"),
                        "material_fingerprint": scheduled_meta.get("material_fingerprint"),
                        "covered_variant_ids": list(
                            scheduled_meta.get("covered_variant_ids") or []
                        ),
                        "groups": groups,
                        "bounded": dict(scheduled_meta.get("bounded") or {}),
                    }
                )
            except Exception:
                pass
        applied_issuance = None
        if guided_applied and guidance_info.get("available"):
            applied_issuance = guidance_info["available"][0]
            try:
                materials.append(
                    {
                        "type": "system_guidance",
                        "authority": "room_scenario_snapshot",
                        "note": (applied_issuance.get("config") or {}).get("note") or "",
                        **guidance.describe_issuance(applied_issuance, cohort.account_id),
                    }
                )
            except Exception:
                pass
        received = {
            "trigger": trigger_kind,
            "event": trigger_payload,
            "visible_news": _reader_visible_material(reader),
            "market_phase": market_phase.value,
            "attention": "forced" if force else "broadcast_attention_gate_passed",
            "account": {
                "cohort_id": cohort.cohort_id,
                "bot_id": cohort.bot_id,
                "cash": float(ctx.cash),
                "positions": dict(ctx.positions or {}),
            },
        }
        if scheduled_meta:
            received["scheduled_reaction"] = {
                "dedupe_key": scheduled_meta.get("dedupe_key"),
                "task_id": scheduled_meta.get("task_id"),
                "trigger_kind": scheduled_meta.get("trigger_kind"),
                "material_fingerprint": scheduled_meta.get("material_fingerprint"),
                "covered_variant_ids": list(
                    scheduled_meta.get("covered_variant_ids") or []
                ),
            }
        extra = {
            "cohort": {
                "cohort_id": cohort.cohort_id,
                "bot_id": cohort.bot_id,
                "persona": _cohort_persona(cohort),
                "judgment_mode": cohort.judgment_mode,
            },
            "guidance": {
                "available": [
                    {
                        "issuance_id": item["issuance_id"],
                        "guidance_id": item["guidance_id"],
                        "decision": item["decision"],
                    }
                    for item in (guidance_info.get("available") or [])
                ],
                "skipped": list(guidance_info.get("skipped") or []),
                "missed": list(guidance_info.get("missed") or []),
                "delivery": guidance_info.get("delivery"),
                "applied": bool(guided_applied),
                "applied_issuance_id": applied_issuance["issuance_id"] if applied_issuance else "",
            },
        }
        if cancelled_orders:
            extra["cancelled_orders"] = list(cancelled_orders)
        if scheduled_meta:
            extra["scheduled_reaction"] = {
                **dict(scheduled_meta),
                "cancelled_orders": list(cancelled_orders or []),
            }
        trace.record_trace(
            role=trace.ROLE_TRADER,
            agent_id=cohort.bot_id,
            account_id=cohort.account_id,
            trigger_type=trigger_kind,
            trigger_event_id=str(trigger_payload.get("event_id") or ""),
            card_id=reader.source_group,
            variant_id=variant_id,
            guidance_id=str(applied_issuance.get("guidance_id") or "") if applied_issuance else "",
            noticed=bool(judged),
            outcome=outcome,
            received=received,
            materials=materials,
            judgment={"decisions": judged},
            orders=orders,
            fills=fills,
            failures=failures,
            extra=extra,
            now=now,
        )
    except Exception:
        _log.exception("Failed to record trader reaction trace for %s", cohort.bot_id)
