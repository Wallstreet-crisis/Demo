from __future__ import annotations

import json
import math
import random
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services.game_time import economic_now

# 兼容历史事件流中两种广播事件枚举写法。
BROADCAST_EVENT_TYPES = ("news.broadcasted", "EventType.NEWS_BROADCASTED")
DELIVERED_EVENT_TYPES = ("news.delivered", "EventType.NEWS_DELIVERED")

#: Recovery marker written by ``news_tick_recovery.append_scenario_settled``.
#: Its payload names the exact version a scenario decision produced.
SCENARIO_SETTLED_EVENT = "news.scenario.settled"

#: Reason recorded when a routine operating/earnings report targets an issuer
#: that has already exited (see ``exited_issuer_operating_report``).
EXITED_ISSUER_FAILURE_REASON = "ISSUER_EXITED"

#: Explicit author opt-outs for the exited-issuer guard.  Old news, follow-up
#: accountability, liquidation updates and substitute reports are legitimate
#: after an exit; ordinary operating announcements are not.
EXITED_REPORT_EXEMPT_SEMANTICS = frozenset(
    {
        "retrospective",
        "accountability",
        "liquidation",
        "old_news",
        "recap",
        "obituary",
        "substitute",
        "succession",
    }
)
EXITED_REPORT_EXEMPT_TAGS = frozenset(
    {
        "retrospective",
        "accountability",
        "liquidation",
        "old_news",
        "recap",
        "obituary",
        "substitute",
        "succession",
        "operating_report_exempt",
    }
)
_COMPANY_PREMISE_TYPES = frozenset({"company_state", "company_not_exited"})


class ScenarioConditionError(ValueError):
    """world_v1 条件格式或读取异常（调用方必须按失败关闭处理）。"""


@dataclass(frozen=True)
class ScenarioDecision:
    action: str  # wait | ready | blocked | success | failure
    reason: str = ""
    failure_text: Optional[str] = None


def _parse_time(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_now(now: Any = None) -> datetime:
    """Use the caller's snapshot when given; otherwise fall back to the room clock."""
    dt = _parse_time(now)
    return dt or economic_now()


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def parse_world_v1(success_criteria: Any) -> Optional[Dict[str, Any]]:
    """返回 world_v1 字典；无 world_v1 的旧卡返回 None。"""
    if success_criteria is None:
        return None
    if not isinstance(success_criteria, dict) or success_criteria.get("__invalid__"):
        raise ScenarioConditionError("invalid success_criteria")
    if "world_v1" not in success_criteria:
        return None
    world = success_criteria["world_v1"]
    if not isinstance(world, dict):
        raise ScenarioConditionError("world_v1 must be a dict")
    if world.keys() - {"min_window_seconds", "min_cash", "active_symbol", "company_state",
                       "requires_broadcast_card", "excludes_broadcast_card",
                       "world_fact", "excludes_world_fact"}:
        raise ScenarioConditionError("unknown world_v1 condition")
    return world


def _parent_variants(parent_card_id: str) -> List[str]:
    conn = get_connection()
    rows = conn.execute(
        "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL",
        (str(parent_card_id),),
    ).fetchall()
    return [str(r["variant_id"]) for r in rows if r["variant_id"]]


def _event_payload(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw) if raw else {}
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _variant_rows(card_id: str) -> List[Dict[str, Any]]:
    try:
        rows = get_connection().execute(
            "SELECT variant_id, text, author_id, parent_variant_id, mutation_depth, "
            "published_at, rowid AS variant_rowid FROM news "
            "WHERE card_id = ? AND variant_id IS NOT NULL ORDER BY rowid ASC",
            (str(card_id),),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(row) for row in rows]


def _settled_payload(card_id: str, outcome: str) -> Dict[str, Any] | None:
    try:
        rows = get_connection().execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND json_extract(payload_json, '$.card_id') = ? ORDER BY rowid DESC LIMIT 20",
            (SCENARIO_SETTLED_EVENT, str(card_id)),
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    wanted = str(outcome or "").upper()
    for row in rows:
        payload = _event_payload(row["payload_json"])
        if str(payload.get("outcome") or "").upper() == wanted:
            return payload
    return None


def _settled_variant_id(card_id: str, outcome: str) -> str | None:
    payload = _settled_payload(card_id, outcome)
    if payload is None:
        return None
    variant_id = payload.get("variant_id")
    if isinstance(variant_id, str) and variant_id.strip():
        return variant_id.strip()
    return None


def scenario_success_variant_id(card_id: str) -> str | None:
    """Exact version a scenario card produced when it succeeded.

    The authoritative source is the ``news.scenario.settled`` marker written by
    the tick/recovery path.  Legacy fixtures without that marker fall back to
    the card's own first direct version (no parent, depth 0, publisher/system
    author, not the failure alternative).  A mutated/reverse version or the
    failure alternative is never returned.
    """
    settled = _settled_variant_id(str(card_id), "SUCCESS")
    if settled:
        return settled
    card = None
    try:
        card = news_db.get_main_card(str(card_id))
    except sqlite3.OperationalError:
        card = None
    rows = _variant_rows(card_id)
    if not rows:
        return None
    failure_text = _failure_text(card) if card is not None else None
    publisher = (getattr(card, "publisher_id", None) or "system") if card is not None else "system"
    for row in rows:
        text = str(row.get("text") or "")
        if failure_text is not None and text == failure_text:
            continue
        if row.get("parent_variant_id") is not None:
            continue
        if int(row.get("mutation_depth") or 0) != 0:
            continue
        author = str(row.get("author_id") or "")
        if author and author not in {str(publisher), "system"}:
            continue
        return str(row["variant_id"])
    return None


def scenario_failure_variant_id(card_id: str) -> str | None:
    """Exact alternative-report version produced when a scenario card failed."""
    settled = _settled_variant_id(str(card_id), "FAILURE")
    if settled:
        return settled
    card = None
    try:
        card = news_db.get_main_card(str(card_id))
    except sqlite3.OperationalError:
        card = None
    failure_text = _failure_text(card) if card is not None else None
    if failure_text is None:
        return None
    for row in _variant_rows(card_id):
        if str(row.get("text") or "") == failure_text:
            return str(row["variant_id"])
    return None


def _iter_broadcast_events():
    marks = ",".join("?" for _ in BROADCAST_EVENT_TYPES)
    try:
        rows = get_connection().execute(
            f"SELECT occurred_at, payload_json FROM events "
            f"WHERE event_type IN ({marks}) ORDER BY rowid ASC",
            BROADCAST_EVENT_TYPES,
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    events = []
    for row in rows:
        payload = _event_payload(row["payload_json"])
        dt = _parse_time(row["occurred_at"]) or _parse_time(payload.get("broadcasted_at"))
        if dt is not None:
            events.append((dt, payload))
    return events


def success_variant_broadcast_at(
    card_id: str, *, now: datetime | None = None
) -> Optional[datetime]:
    """Earliest broadcast time of the card's own success version (or None).

    A broadcast of a derived/reverse version, the failure alternative or an
    unpublished original never counts.  Legacy data with no version rows at all
    (direct broadcast fixtures) still matches by card id.
    """
    now_dt = _normalize_now(now)
    success_variant = scenario_success_variant_id(card_id)
    if success_variant:
        for dt, payload in _iter_broadcast_events():
            if str(payload.get("variant_id") or "") == success_variant and dt <= now_dt:
                return dt
        return None
    rows = _variant_rows(card_id)
    if rows:
        return None
    for dt, payload in _iter_broadcast_events():
        if str(payload.get("card_id") or "") == str(card_id) and dt <= now_dt:
            return dt
    return None


def get_parent_activity_start(
    parent_card_id: str, *, now: datetime | None = None
) -> Optional[datetime]:
    """父版本成功版本最早一次真实投递或广播时间（只看 now 及以前）。

    事件流的 occurred_at 由经济时钟写入，是窗口的真实业务时间；旧数据或
    直接写投递表的记录才回退到 news_deliveries.delivered_at。  只统计父卡
    自己的成功版本；反向改稿/失败替代稿的投递不开启成功窗口。旧数据无任何
    版本行时保留按卡号匹配的兼容语义。
    """
    now_dt = _normalize_now(now)
    try:
        success_variant = scenario_success_variant_id(parent_card_id)
        rows = _variant_rows(parent_card_id)
        legacy_card_wide = success_variant is None and not rows
        target_variants = (
            {success_variant}
            if success_variant
            else (set(_parent_variants(parent_card_id)) if legacy_card_wide else set())
        )
        conn = get_connection()
        delivery_starts: List[datetime] = []
        event_starts: List[datetime] = []
        if success_variant:
            delivery_rows = conn.execute(
                "SELECT delivered_at FROM news_deliveries WHERE variant_id = ?",
                (success_variant,),
            ).fetchall()
        elif legacy_card_wide and target_variants:
            marks = ",".join("?" for _ in target_variants)
            delivery_rows = conn.execute(
                f"SELECT delivered_at FROM news_deliveries "
                f"WHERE card_id = ? OR variant_id IN ({marks})",
                (str(parent_card_id), *sorted(target_variants)),
            ).fetchall()
        elif legacy_card_wide:
            delivery_rows = conn.execute(
                "SELECT delivered_at FROM news_deliveries WHERE card_id = ?",
                (str(parent_card_id),),
            ).fetchall()
        else:
            delivery_rows = []
        for row in delivery_rows:
            dt = _parse_time(row["delivered_at"])
            if dt is not None and dt <= now_dt:
                delivery_starts.append(dt)

        event_types = (*BROADCAST_EVENT_TYPES, *DELIVERED_EVENT_TYPES)
        marks = ",".join("?" for _ in event_types)
        event_rows = conn.execute(
            f"SELECT occurred_at, payload_json FROM events WHERE event_type IN ({marks})",
            event_types,
        ).fetchall()
        for row in event_rows:
            payload = _event_payload(row["payload_json"])
            variant_id = str(payload.get("variant_id") or "")
            payload_card = str(payload.get("card_id") or "")
            if success_variant:
                if variant_id != success_variant:
                    continue
            elif legacy_card_wide:
                if payload_card != str(parent_card_id) and variant_id not in target_variants:
                    continue
            else:
                continue
            dt = _parse_time(row["occurred_at"])
            if dt is None:
                dt = _parse_time(payload.get("broadcasted_at") or payload.get("delivered_at"))
            if dt is not None and dt <= now_dt:
                event_starts.append(dt)
        starts = event_starts or delivery_starts
        return min(starts) if starts else None
    except Exception:
        return None


def card_was_broadcast(card_id: str, *, now: datetime | None = None) -> bool:
    """Legacy whole-card broadcast predicate (兼容语义，不用于公告/事实判断).

    Returns True when *any* version of the card (or a broadcast event naming the
    card without a known version row) was broadcast at or before ``now``.  This
    intentionally keeps the old "整卡或任一变体" meaning for old templates.
    Use :func:`card_was_successfully_broadcast` or
    :func:`success_variant_broadcast_at` when the question is whether the card's
    own success version / an official report actually aired: a reverse copy or
    a failure alternative must not count there.
    """
    now_dt = _normalize_now(now)
    variants = _parent_variants(card_id)
    conn = get_connection()
    marks = ",".join("?" for _ in BROADCAST_EVENT_TYPES)
    rows = conn.execute(
        f"SELECT occurred_at, payload_json FROM events WHERE event_type IN ({marks})",
        BROADCAST_EVENT_TYPES,
    ).fetchall()
    variant_set = set(variants)
    for row in rows:
        payload = _event_payload(row["payload_json"])
        payload_card = str(payload.get("card_id") or "")
        payload_variant = str(payload.get("variant_id") or "")
        if payload_card != str(card_id) and payload_variant not in variant_set:
            continue
        dt = _parse_time(row["occurred_at"]) or _parse_time(payload.get("broadcasted_at"))
        if dt is not None and dt <= now_dt:
            return True
    return False


def _card_success_state(card_id: str) -> bool:
    """Whether a scenario card's own resolution allows its broadcast to count.

    A failed public decision still broadcasts an *alternative* report (for
    example "the auction was cancelled") under the same ``card_id``.  That
    report is evidence that the card's success event did **not** happen, so it
    must not satisfy ``requires_broadcast_card`` or trigger
    ``excludes_broadcast_card``.  Legacy broadcast events that have no scenario
    main-card row (old data and direct event fixtures) are still accepted.
    """
    from ifrontier.infra.sqlite import news as news_db

    try:
        state = news_db.get_scenario_state(str(card_id))
    except Exception:
        return True
    if state is None:
        return True
    if state.get("is_suppressed"):
        return False
    outcome = str(state.get("scenario_outcome") or "").upper()
    if outcome in {"FAILURE", "SUPPRESSED"}:
        return False
    return True


def card_was_successfully_broadcast(
    card_id: str, *, now: datetime | None = None
) -> bool:
    """True only when the card succeeded and its *own success version* was broadcast.

    Compatibility rules (design review 20 §3):

    * FAILURE / SUPPRESSED cards never qualify, even though the failure
      alternative is broadcast under the same card id;
    * a broadcast of a mutated/reverse version or of the failure alternative
      does not qualify when the success version was never broadcast;
    * a success version delivered privately (not broadcast) does not qualify;
    * legacy data with no version rows at all still matches a direct broadcast
      event naming the card id.
    """
    if not _card_success_state(card_id):
        return False
    return success_variant_broadcast_at(card_id, now=now) is not None


def get_parent_success_state(parent_card_id: str) -> str:
    """返回 success / pending / failed；失败父节点不能开启任何成功子节点。"""
    from ifrontier.infra.sqlite import news as news_db

    state = news_db.get_scenario_state(parent_card_id)
    if state is None:
        return "failed"
    outcome = state.get("scenario_outcome")
    if outcome == "SUCCESS":
        return "success"
    if outcome in {"FAILURE", "SUPPRESSED"}:
        return "failed"
    if state.get("is_suppressed"):
        return "failed"
    # A reverse/mutated copy or a failure alternative is not a success version.
    # The settled marker or the card's own direct success version is.
    if scenario_success_variant_id(parent_card_id):
        return "success"
    card = None
    try:
        card = news_db.get_main_card(str(parent_card_id))
    except sqlite3.OperationalError:
        card = None
    is_scenario = card is not None and bool(card.scheduled_at or card.scenario_id)
    if not is_scenario and news_db.has_variant(parent_card_id):
        # Legacy non-scenario parent: any emitted version still means emitted.
        return "success"
    return "pending"


def _window_seconds(world: Dict[str, Any]) -> Optional[float]:
    if "min_window_seconds" not in world:
        return None
    value = world.get("min_window_seconds")
    if not _is_number(value) or not 0 <= float(value) < timedelta.max.total_seconds():
        raise ScenarioConditionError("invalid min_window_seconds")
    return float(value)


def evaluate_prerequisites(card: Any, *, now: datetime | None = None) -> ScenarioDecision:
    """检查父节点状态与真实投递/广播后的最小窗口；未到时间保持 pending。"""
    now_dt = _normalize_now(now)
    try:
        world = parse_world_v1(getattr(card, "success_criteria", None))
    except ScenarioConditionError:
        # 交给 due 评估统一按条件异常失败关闭。
        return ScenarioDecision("ready")

    parent_id = getattr(card, "parent_card_id", None)
    if parent_id:
        state = get_parent_success_state(str(parent_id))
        if state == "failed":
            return ScenarioDecision("blocked", reason="PARENT_FAILED")
        if state != "success":
            return ScenarioDecision("wait", reason="PARENT_PENDING")
        if world is not None and "min_window_seconds" in world:
            try:
                window = _window_seconds(world)
            except ScenarioConditionError:
                return ScenarioDecision("ready")
            start = get_parent_activity_start(str(parent_id), now=now_dt)
            if start is None:
                return ScenarioDecision("wait", reason="PARENT_NOT_DELIVERED")
            if (now_dt - start).total_seconds() < float(window or 0.0):
                return ScenarioDecision("wait", reason="WINDOW_PENDING")
    return ScenarioDecision("ready")


def _failure_text(card: Any) -> Optional[str]:
    outcome = getattr(card, "failure_outcome", None)
    if not isinstance(outcome, dict) or outcome.get("__invalid__"):
        return None
    text = outcome.get("text")
    if isinstance(text, str) and text.strip():
        return text
    return None


def failure_text_for_card(card: Any) -> Optional[str]:
    """Public view of the authored alternative report (``failure_outcome.text``).

    Used by crash recovery to finish a failed decision without re-evaluating
    its world conditions (the decision was already reached and persisted).
    """
    return _failure_text(card)


def _evaluate_conditions(
    world: Dict[str, Any], *, now: datetime, parent_card_id: Optional[str]
) -> tuple[bool, str]:
    if "min_window_seconds" in world:
        _window_seconds(world)
        if not parent_card_id:
            raise ScenarioConditionError("min_window_seconds requires parent_card_id")

    conn = get_connection()
    if "min_cash" in world:
        spec = world["min_cash"]
        if not isinstance(spec, dict):
            raise ScenarioConditionError("min_cash must be a dict")
        account_id = spec.get("account_id")
        amount = spec.get("amount")
        if not isinstance(account_id, str) or not account_id.strip():
            raise ScenarioConditionError("invalid min_cash.account_id")
        if not _is_number(amount) or float(amount) < 0:
            raise ScenarioConditionError("invalid min_cash.amount")
        row = conn.execute(
            "SELECT cash FROM accounts WHERE account_id = ?",
            (account_id.strip().lower(),),
        ).fetchone()
        if row is None:
            return False, "MIN_CASH_NOT_MET"
        try:
            cash = float(row["cash"])
        except (TypeError, ValueError):
            return False, "MIN_CASH_NOT_MET"
        if not math.isfinite(cash) or cash + 1e-9 < float(amount):
            return False, "MIN_CASH_NOT_MET"

    if "world_fact" in world:
        from ifrontier.services import world_facts

        for fact_key, statuses in _parse_world_fact_specs(
            world["world_fact"], name="world_fact"
        ):
            state = world_facts.get_fact_state(
                fact_key, as_of=now, audience="internal"
            )
            if not _world_fact_condition_matches(state, statuses):
                return False, "WORLD_FACT_NOT_SATISFIED"

    if "excludes_world_fact" in world:
        from ifrontier.services import world_facts

        for fact_key, statuses in _parse_world_fact_specs(
            world["excludes_world_fact"], name="excludes_world_fact"
        ):
            state = world_facts.get_fact_state(
                fact_key, as_of=now, audience="internal"
            )
            if _world_fact_condition_matches(state, statuses):
                return False, "EXCLUDED_WORLD_FACT_PRESENT"

    if "company_state" in world:
        from ifrontier.infra.sqlite.companies import STATES, current_company

        spec = world["company_state"]
        if (not isinstance(spec, dict) or not isinstance(spec.get("symbol"), str)
                or not isinstance(spec.get("state"), str) or spec["state"] not in STATES):
            raise ScenarioConditionError("invalid company_state")
        company = current_company(spec["symbol"])
        if not company or company["state"] != spec["state"]:
            return False, "COMPANY_STATE_MISMATCH"

    if "active_symbol" in world:
        symbol = world["active_symbol"]
        if not isinstance(symbol, str) or not symbol.strip():
            raise ScenarioConditionError("invalid active_symbol")
        from ifrontier.infra.sqlite.securities import get_security

        security = get_security(symbol.strip())
        if security is None or str(security.status).upper() != "TRADABLE":
            return False, "ACTIVE_SYMBOL_NOT_TRADABLE"

    if "requires_broadcast_card" in world:
        card_id = world["requires_broadcast_card"]
        if not isinstance(card_id, str) or not card_id.strip():
            raise ScenarioConditionError("invalid requires_broadcast_card")
        if not card_was_successfully_broadcast(card_id.strip(), now=now):
            return False, "REQUIRED_BROADCAST_MISSING"

    if "excludes_broadcast_card" in world:
        card_id = world["excludes_broadcast_card"]
        if not isinstance(card_id, str) or not card_id.strip():
            raise ScenarioConditionError("invalid excludes_broadcast_card")
        if card_was_successfully_broadcast(card_id.strip(), now=now):
            return False, "EXCLUDED_BROADCAST_PRESENT"
    return True, ""


# --- world_fact conditions ----------------------------------------------------

#: States an authored ``world_v1`` fact condition may ask for.  ``OCCURRED`` is
#: an alias for "happened" (internal ``UNDISCLOSED`` or ``PUBLISHED``); a
#: future ``CANDIDATE`` never satisfies an occurred condition.  Public-facing
#: branches should require ``PUBLISHED`` so an undisclosed fact cannot leak.
WORLD_FACT_CONDITION_STATES = frozenset(
    {"OCCURRED", "UNDISCLOSED", "PUBLISHED", "CANDIDATE", "RETRACTED", "ABSENT"}
)


def _parse_world_fact_specs(
    value: Any, *, name: str
) -> List[tuple[str, List[str]]]:
    """Validate ``world_fact`` / ``excludes_world_fact`` specs (dict or list)."""
    raw_specs = list(value) if isinstance(value, (list, tuple)) else [value]
    if not raw_specs:
        raise ScenarioConditionError(f"{name} must not be empty")
    parsed: List[tuple[str, List[str]]] = []
    for spec in raw_specs:
        if not isinstance(spec, dict) or spec.keys() - {"fact_key", "status"}:
            raise ScenarioConditionError(f"invalid {name}")
        fact_key = spec.get("fact_key")
        if not isinstance(fact_key, str) or not fact_key.strip():
            raise ScenarioConditionError(f"invalid {name}.fact_key")
        raw_status = spec.get("status", ["OCCURRED"])
        statuses = (
            list(raw_status)
            if isinstance(raw_status, (list, tuple))
            else [raw_status]
        )
        if not statuses:
            raise ScenarioConditionError(f"invalid {name}.status")
        normalized: List[str] = []
        for state in statuses:
            if not isinstance(state, str) or state.strip().upper() not in WORLD_FACT_CONDITION_STATES:
                raise ScenarioConditionError(f"invalid {name}.status")
            if state.strip().upper() not in normalized:
                normalized.append(state.strip().upper())
        parsed.append((fact_key.strip(), normalized))
    return parsed


def _world_fact_condition_matches(state: str, statuses: List[str]) -> bool:
    if state in statuses:
        return True
    # OCCURRED means "the fact has happened", whether or not it was published.
    return "OCCURRED" in statuses and state in {"UNDISCLOSED", "PUBLISHED"}


def _report_semantics(card: Any) -> str:
    criteria = getattr(card, "success_criteria", None)
    if not isinstance(criteria, dict) or criteria.get("__invalid__"):
        return ""
    value = criteria.get("report_semantics")
    return value.strip().lower() if isinstance(value, str) else ""


def _explicit_company_handling(card: Any, world: Optional[Dict[str, Any]]) -> bool:
    """Whether the author already decided how this card reacts to company state."""
    if world is not None and "company_state" in world:
        return True
    try:
        from ifrontier.infra.sqlite import world_facts as wf_db

        candidate = wf_db.get_plot_candidate_by_card(str(getattr(card, "card_id", "")))
    except Exception:
        candidate = None
    if candidate is None:
        return False
    for premise in wf_db.parse_json_list(candidate.get("premises_json")):
        if isinstance(premise, dict) and str(premise.get("type") or "") in _COMPANY_PREMISE_TYPES:
            return True
    return False


def exited_issuer_operating_report(card: Any) -> List[str]:
    """Target symbols an exited-issuer operating guard would block for ``card``.

    Returns the exited target symbols when the card is an ordinary operating or
    earnings report that would otherwise publish new current-affairs news about
    an issuer that already reached the terminal ``EXITED`` state.  The guard is
    deliberately narrow:

    * cards with an explicit ``world_v1.company_state`` condition, a plot
      candidate carrying a company premise, or an exempt author tag /
      ``report_semantics`` are left to their author (old news, accountability,
      liquidation and substitute reports keep working);
    * macro cards that also target a non-exited company are not treated as
      issuer reports;
    * an explicit ``report_semantics == "operating"`` (or the
      ``operating_report`` tag) is always guarded for an exited target.

    A blocked card fails through the existing failure machinery, so an authored
    ``failure_outcome.text`` becomes the history-compatible alternative report
    and a card without one is silently suppressed with reason ``ISSUER_EXITED``.
    """
    symbols = [
        str(symbol).strip().upper()
        for symbol in (getattr(card, "symbols", None) or [])
        if isinstance(symbol, str) and symbol.strip()
    ]
    if not symbols:
        return []
    try:
        from ifrontier.infra.sqlite.companies import current_company
    except Exception:
        return []
    states: Dict[str, str] = {}
    for symbol in dict.fromkeys(symbols):
        try:
            company = current_company(symbol)
        except sqlite3.OperationalError:
            # Old/uninitialized room without company history: do not invent an
            # exit (the guard is a safety net, not a reason to fail old cards).
            return []
        if company is not None:
            states[symbol] = str(company["state"])
    exited = [symbol for symbol, state in states.items() if state == "EXITED"]
    if not exited:
        return []
    try:
        world = parse_world_v1(getattr(card, "success_criteria", None))
    except ScenarioConditionError:
        return []
    if _explicit_company_handling(card, world):
        return []
    tags = {
        str(tag).strip().lower()
        for tag in (getattr(card, "tags", None) or [])
        if isinstance(tag, str)
    }
    semantics = _report_semantics(card)
    if semantics == "operating" or "operating_report" in tags:
        return exited
    if semantics in EXITED_REPORT_EXEMPT_SEMANTICS or (tags & EXITED_REPORT_EXEMPT_TAGS):
        return []
    kind = str(getattr(card, "kind", "") or "").upper()
    if kind == "EARNINGS":
        return exited
    if kind == "DISCLOSURE":
        # Formal company disclosures project the actual state (including exit).
        return []
    if len(exited) == len(states):
        return exited
    return []


def evaluate_due_card(
    card: Any, *, now: datetime | None = None, rng: Any = random
) -> ScenarioDecision:
    """卡片到期后的世界条件与概率判定；异常/不满足均返回 failure。"""
    now_dt = _normalize_now(now)
    parent_id = getattr(card, "parent_card_id", None)
    try:
        world = parse_world_v1(getattr(card, "success_criteria", None))
        if world is not None:
            ok, reason = _evaluate_conditions(
                world, now=now_dt, parent_card_id=str(parent_id) if parent_id else None
            )
            if not ok:
                return ScenarioDecision("failure", reason=reason, failure_text=_failure_text(card))
    except Exception:
        return ScenarioDecision(
            "failure", reason="CONDITION_ERROR", failure_text=_failure_text(card)
        )

    # Exited-issuer adaptation: a routine operating/earnings node must not start
    # new current-affairs coverage after the issuer reached terminal EXITED.
    # Explicit author conditions / exemptions above keep old news, follow-up
    # accountability, liquidation and substitute reports possible.
    try:
        if exited_issuer_operating_report(card):
            return ScenarioDecision(
                "failure",
                reason=EXITED_ISSUER_FAILURE_REASON,
                failure_text=_failure_text(card),
            )
    except Exception:
        return ScenarioDecision(
            "failure", reason="ISSUER_GUARD_ERROR", failure_text=_failure_text(card)
        )

    raw_prob = getattr(card, "activation_prob", 1.0)
    try:
        prob = float(raw_prob)
    except (TypeError, ValueError):
        prob = 0.0
    if not math.isfinite(prob) or prob <= 0.0:
        return ScenarioDecision(
            "failure", reason="PROBABILITY_FAILURE", failure_text=_failure_text(card)
        )
    if prob < 1.0 and float(rng.random()) >= prob:
        return ScenarioDecision(
            "failure", reason="PROBABILITY_FAILURE", failure_text=_failure_text(card)
        )
    return ScenarioDecision("success")


def evaluate_scenario_card(
    card: Any, *, now: datetime | None = None, rng: Any = random
) -> ScenarioDecision:
    now_dt = _normalize_now(now)
    prereq = evaluate_prerequisites(card, now=now_dt)
    if prereq.action != "ready":
        return prereq
    return evaluate_due_card(card, now=now_dt, rng=rng)
