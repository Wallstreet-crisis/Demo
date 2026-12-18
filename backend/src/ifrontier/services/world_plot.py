"""Replayable plot candidates: premise re-evaluation and branch disposition.

A plot candidate wraps an authored scenario card (an existing news card) with
required premises over world facts, public disclosure and company survival.
``evaluate_candidates`` is a pure replayable read; ``advance_plot`` (called by
``NewsTickEngine.tick`` before scenario cards) cancels, defers or substitutes
candidates whose premise no longer holds, using deterministic plot-outcome
markers so repeated ticks/restarts converge without duplicate events or news.

A failed premise never publishes the candidate's success version and never
fabricates a transaction: ``SUBSTITUTE`` only references a real occurred fact.
A public-facing branch must require ``fact_published`` (or a ``world_v1``
``PUBLISHED`` condition) so an undisclosed occurrence does not leak.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid5

from ifrontier.infra.sqlite import companies
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import world_facts as wf_db
from ifrontier.infra.sqlite import world_plot_instances as inst_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services.news import NewsService
from ifrontier.services import scenario_rules
from ifrontier.services.news_tick_recovery import (
    append_scenario_settled,
    scenario_settled_event_id,
)
from ifrontier.services.world_facts import (
    AUDIENCE_INTERNAL,
    STATUS_UNDISCLOSED,
    STATUS_PUBLISHED,
    STATUS_RETRACTED,
    WorldFactConflictError,
    WorldFactNotFoundError,
    WorldFactStateError,
    WorldFactValidationError,
    _PROGRESS_NAMESPACE,
    _append_event,
    _atomic,
    _canonical,
    _ensure_schema,
    _event_exists,
    _event_payload,
    _iso,
    _lock_candidate_write,
    _normalize_fact_key,
    _normalize_label,
    _normalize_symbol,
    _optional_time,
    _parse_stored,
    _require_aware,
    _resolve_now,
)
from ifrontier.services.world_facts_views import _internal_view, get_fact_state

MODE_CANCEL = "CANCEL"
MODE_DEFER = "DEFER"
MODE_SUBSTITUTE = "SUBSTITUTE"
CANDIDATE_MODES = frozenset({MODE_CANCEL, MODE_DEFER, MODE_SUBSTITUTE})

PREMISE_FACT_OCCURRED = "fact_occurred"
PREMISE_FACT_NOT_OCCURRED = "fact_not_occurred"
PREMISE_FACT_PUBLISHED = "fact_published"
PREMISE_COMPANY_STATE = "company_state"
PREMISE_COMPANY_NOT_EXITED = "company_not_exited"
PREMISE_TYPES = frozenset(
    {
        PREMISE_FACT_OCCURRED,
        PREMISE_FACT_NOT_OCCURRED,
        PREMISE_FACT_PUBLISHED,
        PREMISE_COMPANY_STATE,
        PREMISE_COMPANY_NOT_EXITED,
    }
)

DECISION_WAIT = "WAIT"
DECISION_READY = "READY"
DECISION_PREMISE_FAILED = "PREMISE_FAILED"
DECISION_SUCCESS = "SUCCESS"
DECISION_FAILURE = "FAILURE"
DECISION_CANCELLED = "CANCELLED"
DECISION_SUBSTITUTED = "SUBSTITUTED"
DECISION_DEFERRED = "DEFERRED"

#: Deterministic marker event for a candidate's progress/terminal outcome.
PLOT_OUTCOME_EVENT = "world.plot.outcome"

#: Reason appended when a candidate loses to a sibling in its exclusive group.
EXCLUSIVE_GROUP_SELECTED = "EXCLUSIVE_GROUP_SELECTED"

#: Candidate outcome -> instance status mirror (best-effort progress metadata).
_INSTANCE_STATUS_FOR_OUTCOME = {
    "READY": "ACTIVE",
    "SUCCESS": "OCCURRED",
    "FAILURE": "FAILED",
    "CANCELLED": "CANCELLED",
    "SUBSTITUTED": "SUBSTITUTED",
}


def _ensure_all_schema() -> None:
    _ensure_schema()
    inst_db.ensure_schema()


def _plot_event_id(candidate_id: str, outcome: str, discriminator: str = "") -> UUID:
    return uuid5(
        _PROGRESS_NAMESPACE, f"plot:{candidate_id}:{outcome}:{discriminator}"
    )


def _normalize_premises(premises: object) -> list[dict[str, Any]]:
    if premises is None:
        return []
    if isinstance(premises, (str, bytes)) or not isinstance(premises, Sequence):
        raise WorldFactValidationError("premises must be a sequence of mappings")
    result: list[dict[str, Any]] = []
    for raw in premises:
        if not isinstance(raw, Mapping):
            raise WorldFactValidationError("each premise must be a mapping")
        premise = dict(raw)
        ptype = str(premise.get("type") or "").strip().lower()
        if ptype not in PREMISE_TYPES:
            raise WorldFactValidationError(f"unknown premise type {premise.get('type')!r}")
        if ptype in {
            PREMISE_FACT_OCCURRED,
            PREMISE_FACT_NOT_OCCURRED,
            PREMISE_FACT_PUBLISHED,
        }:
            fact_key = _normalize_fact_key(premise.get("fact_key"))
            result.append({"type": ptype, "fact_key": fact_key})
        elif ptype == PREMISE_COMPANY_STATE:
            symbol = _normalize_symbol(premise.get("symbol") or premise.get("company"))
            states = premise.get("states")
            if isinstance(states, str):
                states = [states]
            if not isinstance(states, Sequence) or not states:
                raise WorldFactValidationError("company_state premise requires non-empty states")
            normalized_states = []
            for state in states:
                if not isinstance(state, str) or state.strip() not in companies.STATES:
                    raise WorldFactValidationError("invalid company state in premise")
                if state.strip() not in normalized_states:
                    normalized_states.append(state.strip())
            result.append(
                {"type": ptype, "symbol": symbol, "states": normalized_states}
            )
        else:  # company_not_exited
            symbol = _normalize_symbol(premise.get("symbol") or premise.get("company"))
            result.append({"type": ptype, "symbol": symbol})
    return result


def _instance_view(instance_id: str | None) -> dict[str, Any] | None:
    if not instance_id:
        return None
    try:
        instance = inst_db.get_instance(str(instance_id))
    except Exception:
        instance = None
    if instance is None:
        return None
    aftermath = None
    previous_id = instance.get("aftermath_of")
    if previous_id:
        previous = inst_db.get_instance(str(previous_id))
        if previous is not None:
            fact_state = "ABSENT"
            if previous.get("occurred_fact_key"):
                fact_state = get_fact_state(
                    str(previous["occurred_fact_key"]), audience=AUDIENCE_INTERNAL
                )
            aftermath = {
                "instance_id": previous["instance_id"],
                "occurred_fact_key": previous.get("occurred_fact_key"),
                "aftermath_fact_key": previous.get("aftermath_fact_key"),
                "status": previous.get("status"),
                "occurred_fact_state": fact_state,
            }
    return {
        "instance_id": instance["instance_id"],
        "template_key": instance["template_key"],
        "sequence": instance["sequence"],
        "participants": list(instance.get("participants") or []),
        "aftermath_of": instance.get("aftermath_of"),
        "occurred_fact_key": instance.get("occurred_fact_key"),
        "aftermath_fact_key": instance.get("aftermath_fact_key"),
        "status": instance.get("status"),
        "aftermath": aftermath,
    }


def _candidate_to_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    cid = str(row["candidate_id"])
    try:
        group = inst_db.get_group(cid)
    except Exception:
        group = None
    try:
        instance = inst_db.get_instance_by_candidate(cid)
    except Exception:
        instance = None
    return {
        "candidate_id": row["candidate_id"],
        "card_id": row["card_id"],
        "premises": wf_db.parse_json_list(row["premises_json"]),
        "on_premise_failure": row["on_premise_failure"],
        "defer_seconds": row["defer_seconds"],
        "substitute_fact_key": row["substitute_fact_key"],
        "deadline_at": row["deadline_at"],
        "outcome": row["outcome"],
        "reasons": wf_db.parse_json_list(row["reasons_json"]),
        "defer_count": int(row["defer_count"]),
        "last_evaluated_at": row["last_evaluated_at"],
        "recorded_at": row["recorded_at"],
        "updated_at": row["updated_at"],
        "exclusive_group": group,
        "instance": _instance_view(
            str(instance["instance_id"]) if instance is not None else None
        ),
    }


def register_candidate(
    *,
    card_id: str,
    premises: Sequence[Mapping[str, Any]],
    candidate_id: str | None = None,
    on_premise_failure: str = MODE_CANCEL,
    defer_seconds: int | None = None,
    substitute_fact_key: str | None = None,
    deadline_at: datetime | str | None = None,
    exclusive_group: str | None = None,
    instance: Mapping[str, Any] | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Register an authored scenario card as a replayable plot candidate.

    ``premises`` are required conditions (all must hold).  A premise that is
    already definitively false cancels the branch before it can publish its
    success version; ``on_premise_failure`` chooses ``CANCEL``, ``DEFER`` or
    ``SUBSTITUTE``.  ``SUBSTITUTE`` only marks a real occurred fact as the
    replacement reference; it never fabricates a transaction or a report.
    """
    card_key = _normalize_label(card_id, name="card_id")
    try:
        card = news_db.get_main_card(card_key)
    except sqlite3.OperationalError as exc:
        raise WorldFactValidationError("news schema is not initialized") from exc
    if card is None:
        raise WorldFactNotFoundError("scenario card not found")
    if card.variant_id is not None:
        raise WorldFactStateError("scenario card already has an emitted version")
    if not card.scheduled_at:
        raise WorldFactValidationError("scenario card must have a scheduled_at")
    _require_aware(card.scheduled_at, name="card.scheduled_at")
    premise_list = _normalize_premises(premises)
    premises_json = _canonical(premise_list, name="premises")
    mode = str(on_premise_failure or MODE_CANCEL).strip().upper()
    if mode not in CANDIDATE_MODES:
        raise WorldFactValidationError("on_premise_failure must be CANCEL, DEFER or SUBSTITUTE")
    deferred_seconds: int | None = None
    if defer_seconds is not None:
        try:
            deferred_seconds = int(defer_seconds)
        except (TypeError, ValueError) as exc:
            raise WorldFactValidationError("defer_seconds must be a positive integer") from exc
        if deferred_seconds <= 0:
            raise WorldFactValidationError("defer_seconds must be a positive integer")
    if mode == MODE_DEFER and deferred_seconds is None:
        raise WorldFactValidationError("DEFER mode requires defer_seconds")
    sub_key: str | None = None
    if substitute_fact_key is not None:
        sub_key = _normalize_fact_key(substitute_fact_key)
    if mode == MODE_SUBSTITUTE and not sub_key:
        raise WorldFactValidationError("SUBSTITUTE mode requires substitute_fact_key")
    deadline_dt = _optional_time(deadline_at, name="deadline_at")
    deadline_iso = _iso(deadline_dt) if deadline_dt is not None else None
    now_dt = _resolve_now(now)
    recorded_iso = _iso(now_dt)
    cid = (
        _normalize_label(candidate_id, name="candidate_id")
        if candidate_id is not None
        else f"plot:{card_key}"
    )
    group_key: str | None = None
    if exclusive_group is not None:
        group_key = _normalize_label(exclusive_group, name="exclusive_group")
        if len(group_key) > 200:
            raise WorldFactValidationError("exclusive_group is too long")
    try:
        instance_spec = inst_db.normalize_instance_spec(instance)
    except inst_db.WorldPlotInstanceError as exc:
        raise WorldFactValidationError(str(exc)) from exc

    _ensure_all_schema()
    with _atomic() as conn:
        _lock_candidate_write(conn, cid)
        existing = wf_db.get_plot_candidate(cid)
        by_card = wf_db.get_plot_candidate_by_card(card_key)
        if existing is not None:
            existing_group = inst_db.get_group(cid)
            existing_instance = inst_db.get_instance_by_candidate(cid)
            existing_spec = None
            if existing_instance is not None:
                existing_spec = {
                    "template_key": existing_instance["template_key"],
                    "instance_id": existing_instance["instance_id"],
                    "participants": list(existing_instance["participants"]),
                    "aftermath_of": existing_instance["aftermath_of"],
                    "occurred_fact_key": existing_instance["occurred_fact_key"],
                    "aftermath_fact_key": existing_instance["aftermath_fact_key"],
                    "attributes": dict(existing_instance["attributes"]),
                }
            instance_same = True
            if instance_spec is not None and existing_spec is not None:
                requested = dict(instance_spec)
                wanted_id = requested.pop("instance_id")
                have = dict(existing_spec)
                have_id = have.pop("instance_id")
                instance_same = (
                    requested == have and (wanted_id is None or wanted_id == have_id)
                )
            elif instance_spec is not None or existing_spec is not None:
                instance_same = False
            same = (
                existing["card_id"] == card_key
                and existing["premises_json"] == premises_json
                and existing["on_premise_failure"] == mode
                and existing["defer_seconds"] == deferred_seconds
                and existing["substitute_fact_key"] == sub_key
                and existing["deadline_at"] == deadline_iso
                and existing_group == group_key
                and instance_same
            )
            if same:
                return _candidate_to_dict(existing)
            raise WorldFactConflictError(
                "candidate_id was already registered with different semantics"
            )
        if by_card is not None:
            raise WorldFactConflictError(
                "scenario card is already registered under another candidate_id"
            )
        wf_db.insert_plot_candidate(
            candidate_id=cid,
            card_id=card_key,
            premises_json=premises_json,
            on_premise_failure=mode,
            defer_seconds=deferred_seconds,
            substitute_fact_key=sub_key,
            deadline_at=deadline_iso,
            outcome="PENDING",
            reasons_json="[]",
            recorded_at=recorded_iso,
        )
        if group_key is not None:
            try:
                inst_db.insert_group(
                    candidate_id=cid, group_key=group_key, created_at=recorded_iso
                )
            except inst_db.WorldPlotInstanceError as exc:
                raise WorldFactConflictError(str(exc)) from exc
        if instance_spec is not None:
            try:
                inst_db.allocate_instance(
                    spec=instance_spec,
                    card_id=card_key,
                    candidate_id=cid,
                    now_iso=recorded_iso,
                )
            except inst_db.WorldPlotInstanceError as exc:
                raise WorldFactConflictError(str(exc)) from exc
        row = wf_db.get_plot_candidate(cid)
        if row is None:
            raise WorldFactError("failed to persist plot candidate")
        return _candidate_to_dict(row)


def _premise_deadline(candidate: Mapping[str, Any], card: Any) -> datetime | None:
    if candidate.get("deadline_at"):
        return _parse_stored(candidate["deadline_at"])
    return _parse_stored(getattr(card, "scheduled_at", None))


def _last_plot_event(
    candidate_id: str, outcome: str | None = None
) -> dict[str, Any] | None:
    """Read back the latest deterministic plot-outcome marker for a candidate."""
    try:
        rows = get_connection().execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND json_extract(payload_json, '$.candidate_id') = ? "
            "ORDER BY rowid DESC LIMIT 50",
            (PLOT_OUTCOME_EVENT, str(candidate_id)),
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    for row in rows:
        payload = _event_payload(row["payload_json"])
        if outcome is None or str(payload.get("outcome") or "") == outcome:
            return payload
    return None


def _evaluate_premises(
    candidate: Mapping[str, Any],
    *,
    now: datetime,
    deadline: datetime | None,
) -> tuple[list[dict[str, Any]], str, list[str]]:
    """Return (premise results, overall status, reason codes)."""
    due = deadline is None or now >= deadline
    results: list[dict[str, Any]] = []
    statuses: list[str] = []
    reasons: list[str] = []
    for premise in candidate.get("premises") or []:
        ptype = str(premise.get("type") or "")
        status = "FALSE"
        reason = "INVALID_PREMISE"
        if ptype in {
            PREMISE_FACT_OCCURRED,
            PREMISE_FACT_NOT_OCCURRED,
            PREMISE_FACT_PUBLISHED,
        }:
            key = str(premise.get("fact_key") or "")
            state = get_fact_state(key, as_of=now, audience=AUDIENCE_INTERNAL)
            if ptype == PREMISE_FACT_OCCURRED:
                if state in {STATUS_UNDISCLOSED, STATUS_PUBLISHED}:
                    status, reason = "TRUE", "FACT_OCCURRED"
                elif state == STATUS_RETRACTED:
                    status, reason = "FALSE", "FACT_RETRACTED"
                elif due:
                    status, reason = "FALSE", "FACT_NOT_OCCURRED_BY_DEADLINE"
                else:
                    status, reason = "WAIT", "FACT_PENDING"
            elif ptype == PREMISE_FACT_NOT_OCCURRED:
                if state in {STATUS_UNDISCLOSED, STATUS_PUBLISHED}:
                    status, reason = "FALSE", "FACT_OCCURRED"
                elif state == STATUS_RETRACTED:
                    status, reason = "TRUE", "FACT_RETRACTED"
                elif due:
                    status, reason = "TRUE", "FACT_ABSENT_AT_DEADLINE"
                else:
                    status, reason = "WAIT", "FACT_PENDING"
            else:  # FACT_PUBLISHED
                if state == STATUS_PUBLISHED:
                    status, reason = "TRUE", "FACT_PUBLISHED"
                elif state == STATUS_RETRACTED:
                    status, reason = "FALSE", "FACT_RETRACTED"
                elif due:
                    status, reason = "FALSE", "FACT_NOT_PUBLISHED_BY_DEADLINE"
                else:
                    status, reason = "WAIT", "FACT_NOT_YET_PUBLIC"
        elif ptype == PREMISE_COMPANY_STATE:
            symbol = str(premise.get("symbol") or "")
            allowed = set(premise.get("states") or [])
            company = companies.current_company(symbol)
            if company is None:
                status, reason = "FALSE", "COMPANY_NOT_FOUND"
            elif str(company["state"]) in allowed:
                status, reason = "TRUE", "COMPANY_STATE_OK"
            elif str(company["state"]) == "EXITED":
                status, reason = "FALSE", "COMPANY_EXITED"
            else:
                status, reason = "FALSE", "COMPANY_STATE_MISMATCH"
        elif ptype == PREMISE_COMPANY_NOT_EXITED:
            symbol = str(premise.get("symbol") or "")
            company = companies.current_company(symbol)
            if company is None:
                status, reason = "FALSE", "COMPANY_NOT_FOUND"
            elif str(company["state"]) == "EXITED":
                status, reason = "FALSE", "COMPANY_EXITED"
            else:
                status, reason = "TRUE", "COMPANY_ACTIVE"
        results.append(
            {"premise": dict(premise), "status": status, "reason": reason}
        )
        statuses.append(status)
        if status in {"FALSE", "WAIT"}:
            reasons.append(reason)
    overall = (
        "FALSE"
        if "FALSE" in statuses
        else ("WAIT" if "WAIT" in statuses else "TRUE")
    )
    return results, overall, reasons


def _card_state(card_id: str) -> tuple[str, Any]:
    try:
        card = news_db.get_main_card(card_id)
    except sqlite3.OperationalError:
        return "MISSING", None
    if card is None:
        return "MISSING", None
    state = news_db.get_scenario_state(card_id) or {}
    outcome = str(state.get("scenario_outcome") or "").upper()
    suppressed = bool(state.get("is_suppressed"))
    if suppressed and outcome != "FAILURE":
        return "SUPPRESSED", card
    if outcome == "SUCCESS":
        return "SUCCESS", card
    if outcome == "FAILURE":
        return "FAILURE", card
    if outcome == "SUPPRESSED":
        return "SUPPRESSED", card
    # Only the card's own scenario version (settled marker or its first direct
    # success/failure version) means a decision was produced but not yet
    # recorded.  A reverse/mutated copy is not a settled scenario decision.
    if scenario_rules.scenario_success_variant_id(card_id) or scenario_rules.scenario_failure_variant_id(card_id):
        # A version exists without a recorded outcome; recovery will settle it.
        return "VERSION_ONLY", card
    if news_db.has_variant(card_id) and not (card.scheduled_at or card.scenario_id):
        # Legacy non-scenario card whose version was emitted directly.
        return "VERSION_ONLY", card
    return "PENDING", card


def _evaluate_candidate_row(
    row: Mapping[str, Any], *, now: datetime
) -> dict[str, Any]:
    candidate = _candidate_to_dict(row)
    card_key = str(row["card_id"])
    state, card = _card_state(card_key)
    base: dict[str, Any] = {
        "candidate_id": candidate["candidate_id"],
        "card_id": card_key,
        "card_state": state,
        "candidate_outcome": candidate["outcome"],
        "on_premise_failure": candidate["on_premise_failure"],
        "substitute_fact_key": candidate["substitute_fact_key"],
        "defer_seconds": candidate["defer_seconds"],
        "defer_count": candidate["defer_count"],
        "card_scheduled_at": getattr(card, "scheduled_at", None),
        "exclusive_group": candidate.get("exclusive_group"),
        "instance": candidate.get("instance"),
        "premises": [],
        "reasons": [],
    }
    if state == "MISSING":
        base.update(
            {
                "decision": "ERROR",
                "reasons": ["CARD_NOT_FOUND"],
                "deadline_at": None,
            }
        )
        return base
    if state == "SUCCESS":
        base.update({"decision": DECISION_SUCCESS, "outcome": "SUCCESS", "deadline_at": None})
        return base
    if state == "FAILURE":
        base.update({"decision": DECISION_FAILURE, "outcome": "FAILURE", "deadline_at": None})
        return base
    if state == "VERSION_ONLY":
        base.update(
            {
                "decision": "ERROR",
                "reasons": ["VERSION_WITHOUT_OUTCOME"],
                "deadline_at": None,
            }
        )
        return base
    if state == "SUPPRESSED":
        stored = str(candidate["outcome"])
        suppress_reasons = list(candidate["reasons"])
        if not suppress_reasons:
            reason_text = getattr(card, "suppression_reason", None)
            if isinstance(reason_text, str) and reason_text.strip():
                suppress_reasons = [reason_text.strip()]
        if stored == "SUBSTITUTED":
            decision, outcome = DECISION_SUBSTITUTED, "SUBSTITUTED"
            last_event = _last_plot_event(str(candidate["candidate_id"]), "SUBSTITUTED")
            base["substitute_record_id"] = (last_event or {}).get("substitute_record_id")
            base["substitute_fact_key"] = (last_event or {}).get(
                "substitute_fact_key"
            ) or candidate["substitute_fact_key"]
        else:
            decision, outcome = DECISION_CANCELLED, "CANCELLED"
        base.update(
            {
                "decision": decision,
                "outcome": outcome,
                "reasons": suppress_reasons,
                "deadline_at": _iso(_premise_deadline(candidate, card))
                if _premise_deadline(candidate, card)
                else None,
            }
        )
        return base

    deadline = _premise_deadline(candidate, card)
    premise_results, overall, reasons = _evaluate_premises(
        candidate, now=now, deadline=deadline
    )
    base["premises"] = premise_results
    base["deadline_at"] = _iso(deadline) if deadline is not None else None
    base["reasons"] = reasons
    if overall == "FALSE":
        base["decision"] = DECISION_PREMISE_FAILED
    elif overall == "WAIT":
        base["decision"] = DECISION_WAIT
    else:
        base["decision"] = DECISION_READY
    return base


def evaluate_candidates(
    *,
    now: datetime | str | None = None,
    candidate_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Replayably evaluate registered plot candidates without side effects."""
    now_dt = _resolve_now(now)
    _ensure_schema()
    wanted = set(str(c) for c in candidate_ids) if candidate_ids is not None else None
    results: list[dict[str, Any]] = []
    for row in wf_db.list_plot_candidate_rows():
        if wanted is not None and str(row["candidate_id"]) not in wanted:
            continue
        results.append(_evaluate_candidate_row(row, now=now_dt))
    return results


def _plot_event_payload(
    *,
    candidate: Mapping[str, Any],
    decision: Mapping[str, Any],
    outcome: str,
    now: datetime,
    substitute_record_id: str | None = None,
) -> dict[str, Any]:
    return {
        "candidate_id": candidate["candidate_id"],
        "card_id": candidate["card_id"],
        "outcome": outcome,
        "reasons": list(decision.get("reasons") or []),
        "deadline_at": decision.get("deadline_at"),
        "card_scheduled_at": decision.get("card_scheduled_at"),
        "on_premise_failure": candidate["on_premise_failure"],
        "defer_count": candidate["defer_count"],
        "substitute_fact_key": candidate["substitute_fact_key"],
        "substitute_record_id": substitute_record_id,
        "exclusive_group": candidate.get("exclusive_group"),
        "instance_id": (
            (candidate.get("instance") or {}).get("instance_id")
            if isinstance(candidate.get("instance"), Mapping)
            else None
        ),
        "evaluated_at": _iso(now),
    }


def _sync_plot_outcome(
    *,
    event_store: SqliteEventStore,
    candidate: Mapping[str, Any],
    decision: Mapping[str, Any],
    outcome: str,
    now: datetime,
    discriminator: str = "",
    defer_count: int | None = None,
    substitute_record_id: str | None = None,
    extra_reasons: Sequence[str] = (),
    emit_event: bool = True,
) -> tuple[dict[str, Any] | None, bool]:
    """Persist a candidate progress outcome and append its marker once.

    Returns ``(event_dict_or_none, changed)``.  Deterministic event IDs and the
    write lock make repeated ticks/restarts converge without duplicate events.
    """
    cid = str(candidate["candidate_id"])
    instance = candidate.get("instance")
    instance_id = instance.get("instance_id") if isinstance(instance, Mapping) else None
    reasons = list(decision.get("reasons") or [])
    for item in extra_reasons:
        if item not in reasons:
            reasons.append(item)
    event_id = _plot_event_id(cid, outcome, discriminator)
    event_payload = _plot_event_payload(
        candidate=candidate,
        decision={**decision, "reasons": reasons},
        outcome=outcome,
        now=now,
        substitute_record_id=substitute_record_id,
    )
    new_event: dict[str, Any] | None = None
    changed = False
    with _atomic() as conn:
        _lock_candidate_write(conn, cid)
        row = wf_db.get_plot_candidate(cid)
        if row is None:
            return None, False
        current_outcome = str(row["outcome"])
        current_reasons = wf_db.parse_json_list(row["reasons_json"])
        current_defer = int(row["defer_count"])
        target_defer = current_defer if defer_count is None else int(defer_count)
        if (
            current_outcome != outcome
            or current_reasons != reasons
            or current_defer != target_defer
        ):
            wf_db.update_plot_candidate_progress(
                candidate_id=cid,
                outcome=outcome,
                reasons_json=_canonical(reasons, name="reasons"),
                last_evaluated_at=_iso(now),
                updated_at=_iso(now),
                defer_count=target_defer,
            )
            changed = True
        if emit_event and not _event_exists(event_id):
            envelope = _append_event(
                event_store,
                event_id=event_id,
                event_type=PLOT_OUTCOME_EVENT,
                occurred_at=now,
                correlation_id=None,
                actor_id="system",
                payload=event_payload,
            )
            new_event = envelope.model_dump(mode="json")
            changed = True
        if instance_id:
            inst_db.update_instance_status_by_candidate(
                cid,
                _INSTANCE_STATUS_FOR_OUTCOME.get(outcome, "PLANNED"),
                updated_at=_iso(now),
            )
    return new_event, changed


def _cancel_candidate_card(
    *,
    event_store: SqliteEventStore,
    candidate: Mapping[str, Any],
    decision: Mapping[str, Any],
    outcome: str,
    now: datetime,
    reason_code: str,
    substitute_record_id: str | None = None,
) -> dict[str, Any] | None:
    """Suppress a pending scenario card and record a terminal plot outcome."""
    card_key = str(candidate["card_id"])
    instance = candidate.get("instance")
    instance_id = instance.get("instance_id") if isinstance(instance, Mapping) else None
    reasons = list(decision.get("reasons") or [])
    if reason_code not in reasons:
        reasons.append(reason_code)
    event_id = _plot_event_id(str(candidate["candidate_id"]), outcome)
    event_payload = _plot_event_payload(
        candidate=candidate,
        decision={**decision, "reasons": reasons},
        outcome=outcome,
        now=now,
        substitute_record_id=substitute_record_id,
    )
    new_event: dict[str, Any] | None = None
    with _atomic() as conn:
        _lock_candidate_write(conn, str(candidate["candidate_id"]))
        # Never rewrite a card that already published a version.
        state, _card = _card_state(card_key)
        if state in {"SUCCESS", "FAILURE", "VERSION_ONLY", "MISSING"}:
            return None
        current = wf_db.get_plot_candidate(str(candidate["candidate_id"]))
        if current is None:
            return None
        scenario_state = news_db.get_scenario_state(card_key) or {}
        if str(scenario_state.get("scenario_outcome") or "").upper() != "SUPPRESSED":
            news_db.mark_scenario_outcome(card_key, "SUPPRESSED")
        if not scenario_state.get("is_suppressed"):
            news_db.suppress_news(card_key, reason_code)
        if not _event_exists(scenario_settled_event_id(card_key)):
            append_scenario_settled(event_store, card_key, "SUPPRESSED", None, now)
        if (
            str(current["outcome"]) != outcome
            or wf_db.parse_json_list(current["reasons_json"]) != reasons
            or not _event_exists(event_id)
        ):
            wf_db.update_plot_candidate_progress(
                candidate_id=str(candidate["candidate_id"]),
                outcome=outcome,
                reasons_json=_canonical(reasons, name="reasons"),
                last_evaluated_at=_iso(now),
                updated_at=_iso(now),
            )
        if not _event_exists(event_id):
            envelope = _append_event(
                event_store,
                event_id=event_id,
                event_type=PLOT_OUTCOME_EVENT,
                occurred_at=now,
                correlation_id=None,
                actor_id="system",
                payload=event_payload,
            )
            new_event = envelope.model_dump(mode="json")
        if instance_id:
            inst_db.update_instance_status_by_candidate(
                str(candidate["candidate_id"]),
                _INSTANCE_STATUS_FOR_OUTCOME.get(outcome, "CANCELLED"),
                updated_at=_iso(now),
            )
    return new_event


def advance_plot(
    *,
    now: datetime | str | None = None,
    event_store: SqliteEventStore | None = None,
    news_service: NewsService | None = None,
    candidate_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Re-evaluate candidates and apply cancellations/deferrals idempotently.

    Called by ``NewsTickEngine.tick`` before scenario cards are processed and
    available to a test/host for direct replay.  The normal scenario engine
    still publishes success/failure versions; this function only cancels,
    defers or substitutes candidates whose premise no longer holds and records
    deterministic plot-outcome markers.  It never rewrites an existing version
    and never invents a transaction.
    """
    now_dt = _resolve_now(now)
    if event_store is None:
        event_store = SqliteEventStore()
    _ensure_all_schema()
    # Authored cards may carry ``success_criteria.plot_candidate``; register
    # them lazily so the Studio/template path reaches the same decision engine
    # as host-registered candidates.  Existing registrations are left untouched.
    try:
        from ifrontier.services import world_plot_instances

        world_plot_instances.register_embedded_candidates()
    except Exception:
        pass
    wanted = set(str(c) for c in candidate_ids) if candidate_ids is not None else None
    events: list[dict[str, Any]] = []
    evaluated: list[dict[str, Any]] = []
    cancelled: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []

    # A succeeded exclusive-group member wins the group: pending siblings are
    # cancelled with a recorded reason even before their scheduled time.  A
    # failed/suppressed sibling never triggers this pre-pass.
    if wanted is None:
        try:
            from ifrontier.services import world_plot_instances

            events.extend(
                world_plot_instances.cancel_exclusive_group_losers(
                    event_store=event_store, now=now_dt
                )
            )
        except Exception:
            pass

    for row in wf_db.list_plot_candidate_rows():
        candidate = _candidate_to_dict(row)
        cid = candidate["candidate_id"]
        if wanted is not None and cid not in wanted:
            continue
        decision = _evaluate_candidate_row(row, now=now_dt)
        card_key = str(candidate["card_id"])
        card = news_db.get_main_card(card_key)
        if card is None:
            evaluated.append(decision)
            continue
        state = decision["card_state"]
        if state in {"SUCCESS", "FAILURE"}:
            outcome = "SUCCESS" if state == "SUCCESS" else "FAILURE"
            event, _changed = _sync_plot_outcome(
                event_store=event_store,
                candidate=candidate,
                decision=decision,
                outcome=outcome,
                now=now_dt,
            )
            if event is not None:
                events.append(event)
            evaluated.append(decision)
            continue
        if state in {"SUPPRESSED", "MISSING", "VERSION_ONLY"}:
            if state == "SUPPRESSED":
                stored = str(row["outcome"])
                outcome = "SUBSTITUTED" if stored == "SUBSTITUTED" else "CANCELLED"
                decision = {
                    **decision,
                    "decision": (
                        DECISION_SUBSTITUTED
                        if outcome == "SUBSTITUTED"
                        else DECISION_CANCELLED
                    ),
                    "outcome": outcome,
                }
                event, _changed = _sync_plot_outcome(
                    event_store=event_store,
                    candidate=candidate,
                    decision=decision,
                    outcome=outcome,
                    now=now_dt,
                )
                if event is not None:
                    events.append(event)
            evaluated.append(decision)
            continue

        # Pending card: apply the premise decision.
        decision_kind = decision["decision"]
        mode = candidate["on_premise_failure"]
        deadline = _parse_stored(decision.get("deadline_at"))
        card_scheduled = _parse_stored(card.scheduled_at)
        card_is_due = card_scheduled is not None and card_scheduled <= now_dt
        if (
            mode == MODE_DEFER
            and decision_kind == DECISION_WAIT
            and candidate["defer_seconds"]
            and card_is_due
            and deadline is not None
            and now_dt < deadline
        ):
            new_scheduled = card_scheduled + timedelta(
                seconds=int(candidate["defer_seconds"])
            )
            if new_scheduled > deadline:
                new_scheduled = deadline
            if new_scheduled <= card_scheduled:
                new_scheduled = card_scheduled + timedelta(
                    seconds=int(candidate["defer_seconds"])
                )
            target_iso = _iso(new_scheduled)
            new_count = int(row["defer_count"]) + 1
            deferred_decision: dict[str, Any] | None = None
            with _atomic() as conn:
                _lock_candidate_write(conn, cid)
                rescheduled = wf_db.reschedule_pending_scenario_card(card_key, target_iso)
                if rescheduled:
                    defer_reasons = list(decision.get("reasons") or []) + [
                        "DEFERRED_UNTIL_PREMISE_RESOLVES"
                    ]
                    wf_db.update_plot_candidate_progress(
                        candidate_id=cid,
                        outcome="DEFERRED",
                        reasons_json=_canonical(defer_reasons, name="reasons"),
                        last_evaluated_at=_iso(now_dt),
                        updated_at=_iso(now_dt),
                        defer_count=new_count,
                    )
                    deferred_event_id = _plot_event_id(
                        cid, "DEFERRED", f"{new_count}:{target_iso}"
                    )
                    if not _event_exists(deferred_event_id):
                        envelope = _append_event(
                            event_store,
                            event_id=deferred_event_id,
                            event_type=PLOT_OUTCOME_EVENT,
                            occurred_at=now_dt,
                            correlation_id=None,
                            actor_id="system",
                            payload=_plot_event_payload(
                                candidate={**candidate, "defer_count": new_count},
                                decision={
                                    **decision,
                                    "card_scheduled_at": target_iso,
                                    "reasons": defer_reasons,
                                },
                                outcome="DEFERRED",
                                now=now_dt,
                            ),
                        )
                        events.append(envelope.model_dump(mode="json"))
                    deferred_decision = {
                        **decision,
                        "decision": DECISION_DEFERRED,
                        "outcome": "DEFERRED",
                        "card_scheduled_at": target_iso,
                        "defer_count": new_count,
                        "reasons": defer_reasons,
                    }
            if deferred_decision is not None:
                evaluated.append(deferred_decision)
                deferred.append(deferred_decision)
                continue
            # Rescheduling was refused because another worker already claimed or
            # suppressed the card; leave its actual state to the next pass.
            evaluated.append(decision)
            continue
        if decision_kind == DECISION_WAIT:
            if card_is_due:
                # The card's scheduled time has arrived while the premise is
                # still undecided and no deferral was configured.  Never let an
                # unverified branch publish its success version.
                decision = {
                    **decision,
                    "decision": DECISION_CANCELLED,
                    "outcome": "CANCELLED",
                    "reasons": list(decision.get("reasons") or [])
                    + ["PREMISE_UNRESOLVED_AT_SCHEDULE"],
                }
                event = _cancel_candidate_card(
                    event_store=event_store,
                    candidate=candidate,
                    decision=decision,
                    outcome="CANCELLED",
                    now=now_dt,
                    reason_code="PREMISE_UNRESOLVED_AT_SCHEDULE",
                )
                if event is not None:
                    events.append(event)
                evaluated.append(decision)
                cancelled.append(decision)
                continue
            if str(row["outcome"]) != "PENDING":
                _sync_plot_outcome(
                    event_store=event_store,
                    candidate=candidate,
                    decision=decision,
                    outcome="PENDING",
                    now=now_dt,
                    emit_event=False,
                )
            evaluated.append(decision)
            continue
        if decision_kind == DECISION_READY:
            event, _changed = _sync_plot_outcome(
                event_store=event_store,
                candidate=candidate,
                decision=decision,
                outcome="READY",
                now=now_dt,
            )
            if event is not None:
                events.append(event)
            evaluated.append(decision)
            continue

        outcome = "CANCELLED"
        reason_code = "PREMISE_INVALIDATED"
        substitute_record_id: str | None = None
        if mode == MODE_SUBSTITUTE and candidate["substitute_fact_key"]:
            sub_key = str(candidate["substitute_fact_key"])
            sub_state = get_fact_state(sub_key, as_of=now_dt, audience=AUDIENCE_INTERNAL)
            if sub_state in {STATUS_UNDISCLOSED, STATUS_PUBLISHED}:
                outcome = "SUBSTITUTED"
                reason_code = "SUBSTITUTED_BY_OCCURRED_FACT"
                sub_fact = _internal_view(sub_key, as_of=now_dt)
                substitute_record_id = str(sub_fact["record_id"]) if sub_fact else None
            else:
                reason_code = "SUBSTITUTE_FACT_NOT_OCCURRED"
        event = _cancel_candidate_card(
            event_store=event_store,
            candidate=candidate,
            decision=decision,
            outcome=outcome,
            now=now_dt,
            reason_code=reason_code,
            substitute_record_id=substitute_record_id,
        )
        if event is not None:
            events.append(event)
        final_decision = {
            **decision,
            "decision": DECISION_SUBSTITUTED if outcome == "SUBSTITUTED" else DECISION_CANCELLED,
            "outcome": outcome,
            "reasons": list(decision.get("reasons") or []) + [reason_code],
            "substitute_record_id": substitute_record_id,
        }
        evaluated.append(final_decision)
        cancelled.append(final_decision)

    return {
        "now": _iso(now_dt),
        "evaluated": evaluated,
        "cancelled": cancelled,
        "deferred": deferred,
        "events": events,
    }
