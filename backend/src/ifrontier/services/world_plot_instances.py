"""Author-facing plot instance / exclusive-group orchestration.

This is a thin service layer on top of :mod:`ifrontier.services.world_plot`
(candidate decisions) and :mod:`ifrontier.infra.sqlite.world_plot_instances`
(instance and group rows).  Keeping it separate keeps ``world_plot.py`` focused
on premise evaluation and replayable cancellation/deferral/substitution.

Author/template entry points:

* :func:`register_embedded_candidates` -- lazily register cards carrying
  ``success_criteria.plot_candidate`` (idempotent; called by the tick pre-pass);
* :func:`exclusive_group_blocker` / :func:`cancel_for_exclusive_group` -- used
  by the scenario tick so two siblings of one exclusive group can never both
  publish in the same tick;
* ``cancel_exclusive_group_losers`` -- called by ``advance_plot`` once a group
  member has succeeded, cancelling pending siblings with a recorded reason.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import world_facts as wf_db
from ifrontier.infra.sqlite import world_plot_instances as inst_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services import world_plot as plot
from ifrontier.services.world_facts import WorldFactValidationError, _resolve_now

_EMBEDDED_FIELDS = frozenset(
    {
        "candidate_id",
        "premises",
        "on_premise_failure",
        "defer_seconds",
        "substitute_fact_key",
        "deadline_at",
        "exclusive_group",
        "instance",
    }
)


def register_embedded_candidates(
    *, limit: int = 200, strict: bool = False
) -> list[dict[str, Any]]:
    """Register cards carrying ``success_criteria.plot_candidate`` (idempotent).

    Authors/templates put candidate metadata next to ``world_v1``; no host call
    is needed.  Existing registrations, emitted cards and suppressed cards are
    skipped.  ``strict`` re-raises validation/conflict errors instead of
    recording them in the returned list.
    """
    plot._ensure_all_schema()
    try:
        rows = get_connection().execute(
            "SELECT card_id FROM news WHERE variant_id IS NULL "
            "AND success_criteria_json IS NOT NULL AND json_valid(success_criteria_json) "
            "AND json_extract(success_criteria_json, '$.plot_candidate') IS NOT NULL "
            "ORDER BY rowid ASC LIMIT ?",
            (int(limit),),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    results: list[dict[str, Any]] = []
    for row in rows:
        card_key = str(row["card_id"])
        try:
            card = news_db.get_main_card(card_key)
            if (
                card is None
                or card.variant_id is not None
                or card.is_suppressed
                or not card.scheduled_at
                or wf_db.get_plot_candidate_by_card(card_key) is not None
            ):
                continue
            criteria = card.success_criteria if isinstance(card.success_criteria, dict) else {}
            config = criteria.get("plot_candidate")
            if not isinstance(config, Mapping):
                raise WorldFactValidationError("plot_candidate must be a mapping")
            unknown = set(config.keys()) - _EMBEDDED_FIELDS
            if unknown:
                raise WorldFactValidationError(
                    f"unknown plot_candidate field(s): {sorted(unknown)}"
                )
            results.append(
                plot.register_candidate(
                    card_id=card_key,
                    premises=config.get("premises") or [],
                    candidate_id=config.get("candidate_id"),
                    on_premise_failure=config.get("on_premise_failure", plot.MODE_CANCEL),
                    defer_seconds=config.get("defer_seconds"),
                    substitute_fact_key=config.get("substitute_fact_key"),
                    deadline_at=config.get("deadline_at"),
                    exclusive_group=config.get("exclusive_group"),
                    instance=config.get("instance"),
                )
            )
        except Exception as exc:
            if strict:
                raise
            results.append({"card_id": card_key, "error": str(exc)})
    return results


def exclusive_group_blocker(card_id: str) -> dict[str, Any] | None:
    """Return the already-succeeded sibling that blocks ``card_id``'s group."""
    try:
        plot._ensure_all_schema()
        row = wf_db.get_plot_candidate_by_card(str(card_id))
        if row is None:
            return None
        cid = str(row["candidate_id"])
        group = inst_db.get_group(cid)
        if not group:
            return None
        for member in inst_db.list_group_members(group):
            if member == cid:
                continue
            mrow = wf_db.get_plot_candidate(member)
            if mrow is None:
                continue
            mstate, _mcard = plot._card_state(str(mrow["card_id"]))
            if mstate == "SUCCESS" or str(mrow["outcome"]) == "SUCCESS":
                return {
                    "candidate_id": member,
                    "card_id": str(mrow["card_id"]),
                    "exclusive_group": group,
                    "outcome": "SUCCESS",
                }
    except Exception:
        return None
    return None


def cancel_for_exclusive_group(
    *,
    card_id: str,
    winner: Mapping[str, Any],
    now: datetime | str | None = None,
    event_store: SqliteEventStore | None = None,
) -> dict[str, Any] | None:
    """Cancel a pending group sibling and suppress its card with a reason."""
    now_dt = _resolve_now(now)
    event_store = event_store or SqliteEventStore()
    plot._ensure_all_schema()
    row = wf_db.get_plot_candidate_by_card(str(card_id))
    if row is None:
        return None
    candidate = plot._candidate_to_dict(row)
    winner_id = (
        str(winner.get("candidate_id") or "")
        if isinstance(winner, Mapping)
        else str(winner)
    )
    decision = {
        **plot._evaluate_candidate_row(row, now=now_dt),
        "decision": plot.DECISION_CANCELLED,
        "outcome": "CANCELLED",
        "reasons": [plot.EXCLUSIVE_GROUP_SELECTED, f"WINNER:{winner_id}"],
    }
    return plot._cancel_candidate_card(
        event_store=event_store,
        candidate=candidate,
        decision=decision,
        outcome="CANCELLED",
        now=now_dt,
        reason_code=plot.EXCLUSIVE_GROUP_SELECTED,
    )


def cancel_exclusive_group_losers(
    *, event_store: SqliteEventStore, now: datetime
) -> list[dict[str, Any]]:
    groups = inst_db.list_groups()
    if not groups:
        return []
    rows = {str(r["candidate_id"]): r for r in wf_db.list_plot_candidate_rows()}
    events: list[dict[str, Any]] = []
    for _group, members in groups.items():
        winner = None
        for cid in members:
            row = rows.get(cid)
            if row is None:
                continue
            state, _card = plot._card_state(str(row["card_id"]))
            if state == "SUCCESS" or str(row["outcome"]) == "SUCCESS":
                winner = cid
                break
        if winner is None:
            continue
        for cid in members:
            if cid == winner or cid not in rows:
                continue
            row = rows[cid]
            state, _card = plot._card_state(str(row["card_id"]))
            if state in {"SUCCESS", "FAILURE", "VERSION_ONLY", "MISSING"}:
                continue
            if str(row["outcome"]) in {"CANCELLED", "SUBSTITUTED", "SUCCESS", "FAILURE"}:
                continue
            candidate = plot._candidate_to_dict(row)
            decision = {
                **plot._evaluate_candidate_row(row, now=now),
                "decision": plot.DECISION_CANCELLED,
                "outcome": "CANCELLED",
                "reasons": [plot.EXCLUSIVE_GROUP_SELECTED, f"WINNER:{winner}"],
            }
            event = plot._cancel_candidate_card(
                event_store=event_store,
                candidate=candidate,
                decision=decision,
                outcome="CANCELLED",
                now=now,
                reason_code=plot.EXCLUSIVE_GROUP_SELECTED,
            )
            if event is not None:
                events.append(event)
    return events
