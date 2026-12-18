"""Unified intelligence-delivery boundary (P1.3).

All authored/agent-driven message flows share one explicit boundary here:

* **delivery plan** -- an optional author configuration (stored next to
  ``world_v1`` under ``success_criteria.delivery_plan``) describing targeted
  private/promotion steps and public broadcast steps for a story.  A card with
  a plan no longer uses the legacy implicit broadcast; a card without a plan
  keeps the old behaviour unchanged.
* **observer relations** -- steps select recipients from existing identities,
  social relations, company holdings, card ownership or an ordinary-player
  ("life position") pool.  No population/occupation/geography simulation is
  introduced.  When qualified observers are missing the step falls back to its
  configured reserve, then records ``UNFILLED``/``PARTIAL`` with a concrete
  reason (``NO_QUALIFIED_OBSERVER``, ``FALLBACK_EXHAUSTED``, ...).
* **clue lifecycle** -- every step records ``produced_at`` (runtime version
  emitted), ``delivered_at`` (actual receipt), ``effective_at``
  (delivery + authored effective delay) and ``published_at`` (public
  broadcast), plus actual receipts per recipient.
* **idempotency** -- plan/step/receipt ids are deterministic; deliveries go
  through ``NewsService.deliver_variant`` (non-repeatable reason + plan-level
  receipt dedupe); broadcasts use ``broadcast_variant_once`` with a
  deterministic correlation id; bot reactions run at most once per delivery /
  broadcast (marker + existing correlation-scoped decision detection).
* **visibility** -- player-facing reads return only own receipts and already
  public steps; candidate pools/shortfalls/other recipients are host-only.
  Private delivery never enters the public feed and does not change world
  facts or prices.

The module never writes world facts, company state, contracts, orders or
trades.  ``NewsTickEngine.tick`` calls :func:`advance_deliveries` after
scenario cards so a plan's first private step can fire in the same tick that
emitted its version.
"""
from __future__ import annotations

import inspect
import json
import random
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from ifrontier.core.logger import get_logger
from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.infra.sqlite import companies
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_delivery as nd_db
from ifrontier.infra.sqlite.db import get_connection, is_transaction_active, savepoint, transaction
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services import scenario_rules
from ifrontier.services.game_time import economic_now, parse_time_utc
from ifrontier.services.news import NewsService
from ifrontier.services.world_facts import _normalize_fact_key

_log = get_logger(__name__)

_NS = uuid5(NAMESPACE_URL, "ifrontier:news-delivery")
PLAN_EVENT = "news.delivery.plan"
STEP_EVENT = "news.delivery.step"
REACTION_EVENT = "news.delivery.reacted"
_BROADCAST_EVENT_TYPES = ("news.broadcasted", "EventType.NEWS_BROADCASTED")
_DELIVERED_EVENT_TYPES = ("news.delivered", "EventType.NEWS_DELIVERED")
_REACTION_EVENT_TYPES = (
    "ai.commonbot.decision",
    "EventType.AI_COMMONBOT_DECISION",
    "trade.intent_submitted",
    "EventType.TRADE_INTENT_SUBMITTED",
)
CHANNEL_PRIVATE = "private"
CHANNEL_PROMOTION = "promotion"
CHANNEL_BROADCAST = "broadcast"
CHANNELS = frozenset({CHANNEL_PRIVATE, CHANNEL_PROMOTION, CHANNEL_BROADCAST})
VERSION_SUCCESS = "success"
VERSION_FAILURE = "failure"
VERSION_FIRST = "first"
VERSIONS = frozenset({VERSION_SUCCESS, VERSION_FAILURE, VERSION_FIRST})
SUCCESS_STEP_STATUSES = frozenset({"DELIVERED", "PARTIAL"})
MAX_STEPS = 32
MAX_QUOTA = 1000
MAX_CANDIDATES = 64

_PLAN_FIELDS = frozenset(
    {"plan_id", "story_key", "owner_card_id", "steps", "abort_if", "t0"}
)
_STEP_FIELDS = frozenset(
    {
        "step_id", "card_id", "source_card_local_id", "version", "channel",
        "targets", "delivery_reason", "delay_seconds", "effective_delay_seconds",
        "depends_on", "suppress_if", "abort_if", "visibility_level", "from_actor_id",
    }
)
_TARGET_FIELDS = frozenset({"candidates", "quota", "exclude", "fallback", "seed"})
_CONDITION_TYPES = frozenset(
    {
        "fact_occurred",
        "fact_not_occurred",
        "fact_published",
        "company_state",
        "company_not_exited",
        "card_success_broadcast",
    }
)


class NewsDeliveryError(ValueError):
    """Base class for rejected delivery-boundary operations."""


class NewsDeliveryValidationError(NewsDeliveryError):
    """Malformed plan, target, condition or step input."""


class NewsDeliveryNotFoundError(NewsDeliveryError):
    """Unknown plan/card/step."""


class NewsDeliveryConflictError(NewsDeliveryError):
    """A plan id was replayed with different semantics."""


# --- Small helpers -------------------------------------------------------------


def _uuid(*parts: Any) -> UUID:
    return uuid5(_NS, "|".join(str(part) for part in parts))


def _event_id(*parts: Any) -> UUID:
    return uuid5(_NS, "event|" + "|".join(str(part) for part in parts))


def delivery_correlation_id(
    plan_id: str, step_id: str, variant_id: str, user_id: str
) -> UUID:
    """Deterministic correlation shared by one plan delivery and its reaction."""
    return _uuid("delivery", plan_id, step_id, variant_id, user_id)


def broadcast_correlation_id(plan_id: str, step_id: str, variant_id: str) -> UUID:
    """Deterministic correlation shared by one plan broadcast and its reaction."""
    return _uuid("broadcast", plan_id, step_id, variant_id)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _optional_time(value: Any, *, name: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise NewsDeliveryValidationError(f"{name} must be a timezone-aware ISO datetime") from exc
    else:
        raise NewsDeliveryValidationError(f"{name} must be a timezone-aware datetime")
    if dt.tzinfo is None:
        raise NewsDeliveryValidationError(f"{name} must be timezone-aware")
    return dt.astimezone(timezone.utc)


def _resolve_now(now: Any) -> datetime:
    if now is None:
        return economic_now()
    parsed = _optional_time(now, name="now")
    assert parsed is not None
    return parsed


def _parse_stored(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        return parse_time_utc(value)
    except Exception:
        return None


@contextmanager
def _atomic():
    """Join an outer transaction or open one short write transaction."""
    conn = get_connection()
    if is_transaction_active():
        with savepoint(conn) as tx:
            yield tx
    else:
        with transaction() as tx:
            yield tx


def _accepts_now(fn: Any) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "now" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _now_kwargs(fn: Any, now: datetime) -> dict[str, Any]:
    return {"now": now} if _accepts_now(fn) else {}


def _non_empty_str(value: Any, *, name: str, max_len: int = 200) -> str:
    if not isinstance(value, str) or not value.strip():
        raise NewsDeliveryValidationError(f"{name} must be a non-empty string")
    text = value.strip()
    if len(text) > max_len:
        raise NewsDeliveryValidationError(f"{name} is too long")
    return text


def _int_seconds(value: Any, *, name: str) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise NewsDeliveryValidationError(f"{name} must be a non-negative integer")
    if float(value) != int(value) or int(value) < 0:
        raise NewsDeliveryValidationError(f"{name} must be a non-negative integer")
    return int(value)


def _is_trusted_observer(observer: Any) -> bool:
    if observer is None:
        return True
    who = str(observer).strip().lower()
    return who == "" or who.startswith(("host:", "system:"))


def _append_event(
    event_store: SqliteEventStore,
    *,
    event_id: UUID,
    event_type: str,
    occurred_at: datetime,
    actor_id: str,
    payload: dict[str, Any],
    correlation_id: UUID | None = None,
) -> EventEnvelopeJson:
    envelope = EventEnvelopeJson(
        event_id=event_id,
        event_type=event_type,
        occurred_at=occurred_at,
        correlation_id=correlation_id,
        actor={"user_id": actor_id},
        payload=payload,
    )
    event_store.append(envelope)
    return envelope


def _event_exists(event_id: UUID) -> bool:
    try:
        row = get_connection().execute(
            "SELECT 1 FROM events WHERE event_id = ?", (str(event_id),)
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None


def _append_marker(
    event_store: SqliteEventStore,
    *,
    event_id: UUID,
    event_type: str,
    occurred_at: datetime,
    payload: dict[str, Any],
    correlation_id: UUID | None = None,
) -> None:
    """Append a deterministic progress marker once (no duplicate event rows)."""
    if _event_exists(event_id):
        return
    _append_event(
        event_store,
        event_id=event_id,
        event_type=event_type,
        occurred_at=occurred_at,
        actor_id="system",
        payload=payload,
        correlation_id=correlation_id,
    )


def _event_type_row(row: Any) -> dict[str, Any]:
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except (TypeError, ValueError):
        payload = {}
    try:
        actor = json.loads(row["actor_json"] or "{}")
    except (TypeError, ValueError):
        actor = {}
    return {
        "event_id": row["event_id"],
        "event_type": str(row["event_type"]),
        "occurred_at": row["occurred_at"],
        "correlation_id": row["correlation_id"],
        "payload": payload if isinstance(payload, dict) else {},
        "actor": actor if isinstance(actor, dict) else {},
    }


def _stored_event_to_envelope(row: Mapping[str, Any]) -> EventEnvelopeJson | None:
    occurred = _parse_stored(row.get("occurred_at"))
    if occurred is None:
        return None
    corr = None
    if row.get("correlation_id"):
        try:
            corr = UUID(str(row["correlation_id"]))
        except (TypeError, ValueError):
            corr = None
    return EventEnvelopeJson(
        event_id=UUID(str(row["event_id"])),
        event_type=str(row["event_type"]),
        occurred_at=occurred,
        correlation_id=corr,
        actor=row.get("actor") or None,
        payload=row.get("payload") or {},
    )


def _find_delivered_event(correlation_id: UUID) -> EventEnvelopeJson | None:
    marks = ",".join("?" for _ in _DELIVERED_EVENT_TYPES)
    try:
        row = get_connection().execute(
            f"SELECT event_id, event_type, occurred_at, correlation_id, actor_json, payload_json "
            f"FROM events WHERE correlation_id = ? AND event_type IN ({marks}) "
            "ORDER BY rowid ASC LIMIT 1",
            (str(correlation_id), *_DELIVERED_EVENT_TYPES),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    return _stored_event_to_envelope(_event_type_row(row))


def _broadcast_events(*, variant_id: str | None = None, card_id: str | None = None):
    marks = ",".join("?" for _ in _BROADCAST_EVENT_TYPES)
    try:
        rows = get_connection().execute(
            f"SELECT event_id, event_type, occurred_at, correlation_id, actor_json, payload_json "
            f"FROM events WHERE event_type IN ({marks}) ORDER BY rowid ASC",
            _BROADCAST_EVENT_TYPES,
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    result = []
    for row in rows:
        data = _event_type_row(row)
        payload = data["payload"]
        if variant_id is not None and str(payload.get("variant_id") or "") != str(variant_id):
            continue
        if card_id is not None and str(payload.get("card_id") or "") != str(card_id):
            continue
        dt = _parse_stored(data["occurred_at"])
        if dt is not None:
            result.append((dt, data))
    return result


def _bot_reaction_count(correlation_id: UUID | None) -> int:
    if correlation_id is None:
        return 0
    marks = ",".join("?" for _ in _REACTION_EVENT_TYPES)
    try:
        row = get_connection().execute(
            f"SELECT COUNT(*) AS n FROM events WHERE correlation_id = ? "
            f"AND event_type IN ({marks})",
            (str(correlation_id), *_REACTION_EVENT_TYPES),
        ).fetchone()
    except sqlite3.OperationalError:
        return 0
    return int(row["n"] or 0)


# --- Condition normalization / evaluation --------------------------------------


def _normalize_conditions(value: Any, *, name: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    raw_items = list(value) if isinstance(value, (list, tuple)) else [value]
    conditions: list[dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, Mapping):
            raise NewsDeliveryValidationError(f"{name} entries must be mappings")
        ptype = str(raw.get("type") or "").strip().lower()
        if ptype not in _CONDITION_TYPES:
            raise NewsDeliveryValidationError(f"unknown {name} condition type {ptype!r}")
        if ptype in {"fact_occurred", "fact_not_occurred", "fact_published"}:
            key = _normalize_fact_key(raw.get("fact_key"))
            conditions.append({"type": ptype, "fact_key": key})
        elif ptype == "company_state":
            symbol = raw.get("symbol") or raw.get("company")
            if not isinstance(symbol, str) or not symbol.strip():
                raise NewsDeliveryValidationError("company_state requires symbol")
            raw_states = raw.get("states")
            if isinstance(raw_states, str):
                raw_states = [raw_states]
            if not isinstance(raw_states, Sequence) or not raw_states:
                raise NewsDeliveryValidationError("company_state requires non-empty states")
            states: list[str] = []
            for state in raw_states:
                if not isinstance(state, str) or state.strip() not in companies.STATES:
                    raise NewsDeliveryValidationError("invalid company state in condition")
                if state.strip() not in states:
                    states.append(state.strip())
            conditions.append({"type": ptype, "symbol": symbol.strip().upper(), "states": states})
        elif ptype == "company_not_exited":
            symbol = raw.get("symbol") or raw.get("company")
            if not isinstance(symbol, str) or not symbol.strip():
                raise NewsDeliveryValidationError("company_not_exited requires symbol")
            conditions.append({"type": ptype, "symbol": symbol.strip().upper()})
        else:  # card_success_broadcast
            ref = (
                raw.get("card_id")
                or raw.get("card_local_id")
                or raw.get("source_card_local_id")
            )
            card_id = _non_empty_str(ref, name="card_success_broadcast.card_id")
            if not _card_exists(card_id):
                raise NewsDeliveryValidationError(
                    f"{name} references unknown card {card_id!r}"
                )
            conditions.append({"type": ptype, "card_id": card_id})
    return conditions


def _condition_holds(condition: Mapping[str, Any], *, now: datetime) -> bool:
    ptype = str(condition.get("type") or "")
    try:
        if ptype in {"fact_occurred", "fact_not_occurred", "fact_published"}:
            from ifrontier.services import world_facts

            state = world_facts.get_fact_state(
                str(condition.get("fact_key") or ""), as_of=now, audience="internal"
            )
            if ptype == "fact_occurred":
                return state in {"UNDISCLOSED", "PUBLISHED"}
            if ptype == "fact_not_occurred":
                return state not in {"UNDISCLOSED", "PUBLISHED"}
            return state == "PUBLISHED"
        if ptype == "company_state":
            company = companies.current_company(str(condition.get("symbol") or ""))
            return company is not None and str(company["state"]) in set(
                condition.get("states") or []
            )
        if ptype == "company_not_exited":
            company = companies.current_company(str(condition.get("symbol") or ""))
            return company is not None and str(company["state"]) != "EXITED"
        if ptype == "card_success_broadcast":
            return scenario_rules.card_was_successfully_broadcast(
                str(condition.get("card_id") or ""), now=now
            )
    except Exception:
        return False
    return False


def _matched_conditions(
    conditions: Sequence[Mapping[str, Any]], *, now: datetime
) -> list[dict[str, Any]]:
    return [dict(cond) for cond in conditions if _condition_holds(cond, now=now)]


# --- Target / plan normalization ----------------------------------------------


def _normalize_candidate_source(raw: Any, *, name: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise NewsDeliveryValidationError(f"{name} must be a mapping")
    source = str(raw.get("source") or "").strip().lower()
    if source == "users":
        ids = raw.get("ids")
        if isinstance(ids, str):
            ids = [ids]
        if not isinstance(ids, Sequence) or not ids:
            raise NewsDeliveryValidationError(f"{name}.ids must be a non-empty list")
        normalized = []
        for value in ids:
            uid = _non_empty_str(value, name=f"{name}.ids")
            if uid not in normalized:
                normalized.append(uid)
        return {"source": source, "ids": normalized}
    if source in {"followers_of", "followees_of"}:
        actor = raw.get("actor_id") or raw.get("user_id")
        return {"source": source, "actor_id": _non_empty_str(actor, name=f"{name}.actor_id")}
    if source == "holders_of_symbol":
        symbol = raw.get("symbol")
        return {
            "source": source,
            "symbol": _non_empty_str(symbol, name=f"{name}.symbol").upper(),
        }
    if source == "card_owners":
        ref = None
        for candidate_ref in (
            raw.get("card_id"),
            raw.get("source_card_local_id"),
            raw.get("card_local_id"),
        ):
            if isinstance(candidate_ref, str) and candidate_ref.strip() and _card_exists(candidate_ref.strip()):
                ref = candidate_ref.strip()
                break
        if ref is None:
            ref = raw.get("card_id") or raw.get("source_card_local_id") or raw.get("card_local_id")
        card_id = _non_empty_str(ref, name=f"{name}.card_id")
        if not _card_exists(card_id):
            raise NewsDeliveryValidationError(f"{name} references unknown card {card_id!r}")
        return {"source": source, "card_id": card_id}
    if source == "any_user":
        return {"source": source}
    raise NewsDeliveryValidationError(f"unknown observer source {source!r}")


def _normalize_targets(raw: Any, *, name: str = "targets") -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise NewsDeliveryValidationError(f"{name} must be a mapping")
    unknown = set(raw.keys()) - _TARGET_FIELDS
    if unknown:
        raise NewsDeliveryValidationError(f"unknown {name} field(s): {sorted(unknown)}")
    raw_candidates = raw.get("candidates")
    if isinstance(raw_candidates, Mapping):
        raw_candidates = [raw_candidates]
    if not isinstance(raw_candidates, Sequence) or not raw_candidates:
        raise NewsDeliveryValidationError(f"{name}.candidates must be a non-empty list")
    if len(raw_candidates) > MAX_CANDIDATES:
        raise NewsDeliveryValidationError(f"{name} has too many candidate sources")
    candidates = [
        _normalize_candidate_source(item, name=f"{name}.candidates[{index}]")
        for index, item in enumerate(raw_candidates)
    ]
    quota = raw.get("quota", 1)
    if isinstance(quota, bool) or not isinstance(quota, int) or quota < 1 or quota > MAX_QUOTA:
        raise NewsDeliveryValidationError(f"{name}.quota must be an integer in [1, {MAX_QUOTA}]")
    exclude_raw = raw.get("exclude") or []
    if isinstance(exclude_raw, str):
        exclude_raw = [exclude_raw]
    if not isinstance(exclude_raw, Sequence):
        raise NewsDeliveryValidationError(f"{name}.exclude must be a list")
    exclude = []
    for value in exclude_raw:
        uid = _non_empty_str(value, name=f"{name}.exclude")
        if uid not in exclude:
            exclude.append(uid)
    fallback_raw = raw.get("fallback")
    fallback: list[dict[str, Any]] = []
    if fallback_raw is not None:
        if isinstance(fallback_raw, Mapping):
            fallback_raw = fallback_raw.get("candidates", fallback_raw)
        if isinstance(fallback_raw, Mapping):
            fallback_raw = [fallback_raw]
        if not isinstance(fallback_raw, Sequence):
            raise NewsDeliveryValidationError(f"{name}.fallback must be a list or mapping")
        fallback = [
            _normalize_candidate_source(item, name=f"{name}.fallback[{index}]")
            for index, item in enumerate(fallback_raw)
        ]
    seed = raw.get("seed", "")
    if not isinstance(seed, (str, int)):
        raise NewsDeliveryValidationError(f"{name}.seed must be a string or integer")
    return {
        "candidates": candidates,
        "quota": int(quota),
        "exclude": exclude,
        "fallback": fallback,
        "seed": str(seed),
    }


def _card_exists(card_id: str) -> bool:
    try:
        return news_db.get_main_card(card_id) is not None
    except sqlite3.OperationalError:
        return False


def _normalize_steps(
    raw_steps: Any, *, owner_card_id: str | None, now_dt: datetime
) -> list[dict[str, Any]]:
    if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)) or not raw_steps:
        raise NewsDeliveryValidationError("steps must be a non-empty list")
    if len(raw_steps) > MAX_STEPS:
        raise NewsDeliveryValidationError(f"plan has more than {MAX_STEPS} steps")
    steps: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_steps):
        if not isinstance(raw, Mapping):
            raise NewsDeliveryValidationError(f"steps[{index}] must be a mapping")
        unknown = set(raw.keys()) - _STEP_FIELDS
        if unknown:
            raise NewsDeliveryValidationError(
                f"unknown steps[{index}] field(s): {sorted(unknown)}"
            )
        step_id = _non_empty_str(raw.get("step_id"), name=f"steps[{index}].step_id")
        if step_id in seen:
            raise NewsDeliveryValidationError(f"duplicate step_id {step_id!r}")
        seen.add(step_id)
        explicit_card = raw.get("card_id")
        local_card = raw.get("source_card_local_id")
        if explicit_card is not None and local_card is not None and str(explicit_card) != str(local_card):
            # Template import rewrites both to the runtime card id; be tolerant
            # of a package that only syncs ``card_id`` and keeps the local id.
            target_card = explicit_card if _card_exists(str(explicit_card)) else local_card
        else:
            target_card = explicit_card if explicit_card is not None else local_card
        if target_card is None:
            target_card = owner_card_id
        target_card = _non_empty_str(target_card, name=f"steps[{index}].card_id")
        if not _card_exists(target_card):
            raise NewsDeliveryValidationError(
                f"steps[{index}] references unknown card {target_card!r}"
            )
        version = str(raw.get("version") or VERSION_SUCCESS).strip().lower()
        if version not in VERSIONS:
            raise NewsDeliveryValidationError(f"steps[{index}].version must be success, failure or first")
        channel = str(raw.get("channel") or CHANNEL_PRIVATE).strip().lower()
        if channel not in CHANNELS:
            raise NewsDeliveryValidationError(f"steps[{index}].channel must be private, promotion or broadcast")
        targets = None
        if raw.get("targets") is not None:
            targets = _normalize_targets(raw.get("targets"), name=f"steps[{index}].targets")
        if channel in {CHANNEL_PRIVATE, CHANNEL_PROMOTION} and targets is None:
            raise NewsDeliveryValidationError(f"steps[{index}] needs targets for {channel} delivery")
        depends_on_raw = raw.get("depends_on") or []
        if isinstance(depends_on_raw, str):
            depends_on_raw = [depends_on_raw]
        if not isinstance(depends_on_raw, Sequence):
            raise NewsDeliveryValidationError(f"steps[{index}].depends_on must be a list")
        depends_on: list[str] = []
        for dep in depends_on_raw:
            dep_id = _non_empty_str(dep, name=f"steps[{index}].depends_on")
            if dep_id == step_id:
                raise NewsDeliveryValidationError(f"steps[{index}] cannot depend on itself")
            if dep_id not in depends_on:
                depends_on.append(dep_id)
        suppress_if = _normalize_conditions(
            raw.get("suppress_if"), name=f"steps[{index}].suppress_if"
        )
        abort_if = _normalize_conditions(
            raw.get("abort_if"), name=f"steps[{index}].abort_if"
        )
        delivery_reason = None
        if raw.get("delivery_reason") is not None:
            delivery_reason = _non_empty_str(
                raw.get("delivery_reason"), name=f"steps[{index}].delivery_reason"
            )
        from_actor = raw.get("from_actor_id")
        from_actor = (
            _non_empty_str(from_actor, name=f"steps[{index}].from_actor_id")
            if from_actor is not None
            else "system"
        )
        visibility = raw.get("visibility_level")
        if visibility is None:
            visibility = "PRIVATE" if channel == CHANNEL_PRIVATE else "NORMAL"
        else:
            visibility = _non_empty_str(visibility, name=f"steps[{index}].visibility_level")
        steps.append(
            {
                "step_id": step_id,
                "card_id": target_card,
                "version": version,
                "channel": channel,
                "targets": targets,
                "delivery_reason": delivery_reason,
                "delay_seconds": _int_seconds(
                    raw.get("delay_seconds"), name=f"steps[{index}].delay_seconds"
                ),
                "effective_delay_seconds": _int_seconds(
                    raw.get("effective_delay_seconds"),
                    name=f"steps[{index}].effective_delay_seconds",
                ),
                "depends_on": depends_on,
                "suppress_if": suppress_if,
                "abort_if": abort_if,
                "visibility_level": visibility,
                "from_actor_id": from_actor,
            }
        )
    # Validate dependency graph (references + acyclic).
    ids = {step["step_id"] for step in steps}
    for step in steps:
        for dep in step["depends_on"]:
            if dep not in ids:
                raise NewsDeliveryValidationError(
                    f"step {step['step_id']!r} depends on unknown step {dep!r}"
                )
    visiting: set[str] = set()
    visited: set[str] = set()
    by_id = {step["step_id"]: step for step in steps}

    def _visit(node: str) -> None:
        if node in visited:
            return
        if node in visiting:
            raise NewsDeliveryValidationError("step dependency cycle detected")
        visiting.add(node)
        for dep in by_id[node]["depends_on"]:
            _visit(dep)
        visiting.remove(node)
        visited.add(node)

    for node in ids:
        _visit(node)
    return steps


def _normalize_plan(
    config: Mapping[str, Any],
    *,
    owner_card_id: str | None,
    now_dt: datetime,
    default_plan_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(config, Mapping):
        raise NewsDeliveryValidationError("plan config must be a mapping")
    unknown = set(config.keys()) - _PLAN_FIELDS
    if unknown:
        raise NewsDeliveryValidationError(f"unknown plan field(s): {sorted(unknown)}")
    owner = config.get("owner_card_id") or owner_card_id
    if owner is not None:
        owner = _non_empty_str(owner, name="owner_card_id")
        if not _card_exists(owner):
            raise NewsDeliveryValidationError(f"owner card {owner!r} does not exist")
    if owner_card_id is not None and owner is not None and str(owner_card_id) != str(owner):
        raise NewsDeliveryValidationError("plan owner_card_id does not match the owning card")
    steps = _normalize_steps(config.get("steps"), owner_card_id=owner, now_dt=now_dt)
    abort_if = _normalize_conditions(config.get("abort_if"), name="abort_if")
    t0 = None
    if config.get("t0") is not None:
        t0 = _optional_time(config.get("t0"), name="t0")
    elif owner is not None:
        try:
            card = news_db.get_main_card(owner)
        except sqlite3.OperationalError:
            card = None
        if card is not None and card.scheduled_at:
            t0 = _optional_time(card.scheduled_at, name="card.scheduled_at")
    if t0 is None:
        t0 = now_dt
    plan_id = config.get("plan_id") or default_plan_id
    if plan_id is None:
        plan_id = f"plan:{owner}" if owner else f"plan:{now_dt.timestamp()}"
    plan_id = _non_empty_str(plan_id, name="plan_id")
    story_key = config.get("story_key") or (f"card:{owner}" if owner else f"story:{plan_id}")
    story_key = _non_empty_str(story_key, name="story_key")
    return {
        "plan_id": plan_id,
        "story_key": story_key,
        "owner_card_id": owner,
        "steps": steps,
        "abort_if": abort_if,
        "t0": _iso(t0),
        # An explicit authored ``t0`` anchors every non-dependent step; without
        # one, a step targets its own card's resolved schedule (falling back to
        # the owner schedule) so a notice about an earlier root card can air
        # before a later branch that depends on that broadcast.
        "t0_explicit": config.get("t0") is not None,
    }


# --- Registration --------------------------------------------------------------


def _plan_semantics(plan: Mapping[str, Any]) -> str:
    return json.dumps(
        {
            "story_key": plan.get("story_key"),
            "owner_card_id": plan.get("owner_card_id"),
            "steps": plan.get("steps"),
            "abort_if": plan.get("abort_if"),
            "t0": plan.get("t0"),
            "t0_explicit": plan.get("t0_explicit"),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def register_plan(
    *,
    config: Mapping[str, Any] | None = None,
    plan_id: str | None = None,
    story_key: str | None = None,
    owner_card_id: str | None = None,
    steps: Sequence[Mapping[str, Any]] | None = None,
    abort_if: Any = None,
    t0: Any = None,
    now: datetime | str | None = None,
    event_store: SqliteEventStore | None = None,
) -> dict[str, Any]:
    """Register an authored delivery plan (idempotent by ``plan_id``).

    ``config`` is the authored mapping (``delivery_plan``); explicit keyword
    arguments are merged as top-level fields.  Replaying the same plan returns
    the stored plan; replaying the same id with different semantics raises
    :class:`NewsDeliveryConflictError`.
    """
    now_dt = _resolve_now(now)
    event_store = event_store or SqliteEventStore()
    merged: dict[str, Any] = dict(config or {})
    for key, value in (
        ("plan_id", plan_id),
        ("story_key", story_key),
        ("owner_card_id", owner_card_id),
        ("steps", steps),
        ("abort_if", abort_if),
        ("t0", t0),
    ):
        if value is not None:
            if key in merged and merged[key] != value:
                raise NewsDeliveryValidationError(f"{key} given twice with different values")
            merged[key] = value
    normalized = _normalize_plan(
        merged,
        owner_card_id=owner_card_id,
        now_dt=now_dt,
        default_plan_id=f"plan:{owner_card_id}" if owner_card_id else None,
    )
    nd_db.ensure_schema()
    with _atomic():
        existing = nd_db.get_plan(normalized["plan_id"])
        if existing is not None:
            stored = existing["plan"]
            same = (
                str(existing["story_key"]) == normalized["story_key"]
                and str(existing["owner_card_id"] or "") == str(normalized["owner_card_id"] or "")
                and _plan_semantics(stored) == _plan_semantics(normalized)
                and existing.get("abort_if") == normalized["abort_if"]
            )
            if not same:
                raise NewsDeliveryConflictError(
                    "plan_id was already registered with different semantics"
                )
            return {**normalized, "status": existing["status"], "idempotent": True}
        nd_db.insert_plan(
            plan_id=normalized["plan_id"],
            story_key=normalized["story_key"],
            owner_card_id=normalized["owner_card_id"],
            plan_json=json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            abort_if_json=json.dumps(
                normalized["abort_if"], ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ),
            t0=normalized["t0"],
            status="ACTIVE",
            now=_iso(now_dt),
        )
        for step in normalized["steps"]:
            nd_db.insert_step(
                plan_id=normalized["plan_id"],
                step_id=step["step_id"],
                target_card_id=step["card_id"],
                version_role=step["version"],
                channel=step["channel"],
                now=_iso(now_dt),
            )
        _append_marker(
            event_store,
            event_id=_event_id("plan", normalized["plan_id"]),
            event_type=PLAN_EVENT,
            occurred_at=now_dt,
            payload={
                "plan_id": normalized["plan_id"],
                "story_key": normalized["story_key"],
                "owner_card_id": normalized["owner_card_id"],
                "t0": normalized["t0"],
                "status": "ACTIVE",
                "steps": [
                    {
                        "step_id": step["step_id"],
                        "target_card_id": step["card_id"],
                        "version": step["version"],
                        "channel": step["channel"],
                    }
                    for step in normalized["steps"]
                ],
            },
        )
    return {**normalized, "status": "ACTIVE", "idempotent": False}


def register_plan_from_card(
    card_id: str, *, now: datetime | str | None = None, event_store: SqliteEventStore | None = None
) -> dict[str, Any] | None:
    """Register the ``success_criteria.delivery_plan`` embedded on a card."""
    card = news_db.get_main_card(str(card_id))
    if card is None:
        raise NewsDeliveryNotFoundError(f"card {card_id!r} not found")
    criteria = card.success_criteria if isinstance(card.success_criteria, dict) else {}
    config = criteria.get("delivery_plan")
    if config is None:
        return None
    if not isinstance(config, Mapping):
        raise NewsDeliveryValidationError("delivery_plan must be a mapping")
    return register_plan(
        config=config,
        owner_card_id=str(card_id),
        now=now,
        event_store=event_store,
    )


def ensure_embedded_plans(*, limit: int = 200, strict: bool = False) -> list[dict[str, Any]]:
    """Register cards carrying ``success_criteria.delivery_plan`` (idempotent)."""
    nd_db.ensure_schema()
    try:
        rows = get_connection().execute(
            "SELECT card_id FROM news WHERE variant_id IS NULL "
            "AND success_criteria_json IS NOT NULL AND json_valid(success_criteria_json) "
            "AND json_extract(success_criteria_json, '$.delivery_plan') IS NOT NULL "
            "ORDER BY rowid ASC LIMIT ?",
            (int(limit),),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    results: list[dict[str, Any]] = []
    for row in rows:
        card_id = str(row["card_id"])
        try:
            if nd_db.get_plan_by_owner(card_id) is not None:
                continue
            plan = register_plan_from_card(card_id)
            if plan is not None:
                results.append(plan)
        except Exception as exc:
            if strict:
                raise
            results.append({"card_id": card_id, "error": str(exc)})
    return results


def legacy_delivery_suppressed(card_id: str, version_role: str = "success") -> bool:
    """Whether a registered plan owns delivery for this card/version role.

    A plan on the owner card takes over both success and failure alternatives
    (the author can add failure steps explicitly).  A referenced non-owner card
    is taken over only when a step targets that card with the matching role.
    When False, the legacy tick broadcast path applies unchanged.
    """
    try:
        nd_db.ensure_schema()
    except Exception:
        return False
    try:
        if nd_db.get_plan_by_owner(str(card_id)) is not None:
            return True
        role = str(version_role or "success").lower()
        wanted = {"failure"} if role == "failure" else {"success", "first"}
        return any(
            str(step["version_role"]) in wanted
            for step in nd_db.list_steps_for_card(str(card_id))
        )
    except Exception:
        return False
