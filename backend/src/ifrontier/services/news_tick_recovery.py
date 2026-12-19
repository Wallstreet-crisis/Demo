"""Crash recovery and idempotent progress for world-event news ticks.

This module owns the retry/restart boundary for :mod:`ifrontier.services.news_tick`:

* deterministic progress markers stored in the existing event store
  (``news.scenario.settled``, ``news.chain.finalized``, ``news.chain.notified``)
  so repeated ticks, retries and restarts neither re-emit nor re-broadcast a
  decision, and never charge a suppression quota twice;
* pure-ish readers over room SQLite (claimed scenario rows, existing OMEN round
  cards, existing broadcast/bot events) used to decide what is still missing;
* completion routines that publish exactly the missing piece (alternative
  report, success broadcast, one-time bot reaction) and record the marker.

It depends only on infra/news/rules helpers; ``news_tick`` imports it (never
the reverse). Entry points take explicit dependencies instead of the engine.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional
from uuid import NAMESPACE_URL, UUID, uuid5

from ifrontier.core.logger import get_logger
from ifrontier.domain.events.envelope import EventActor, EventEnvelope, EventEnvelopeJson
from ifrontier.domain.events.payloads import (
    NewsChainAbortedPayload,
    NewsTruthRevealedPayload,
)
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_chain as news_chain_db
from ifrontier.infra.sqlite.db import get_connection, transaction
from ifrontier.services import scenario_rules as rules
from ifrontier.services import news_time
from ifrontier.services.game_time import parse_time_utc

_log = get_logger(__name__)

#: Kinds whose public version is broadcast to every user when they succeed.
SCENARIO_BROADCAST_KINDS = frozenset({"MAJOR_EVENT", "WORLD_EVENT", "EARNINGS"})
CHAIN_BROADCAST_KINDS = frozenset({"MAJOR_EVENT", "EARNINGS", "DISCLOSURE", "WORLD_EVENT"})

_BROADCAST_EVENT_TYPES = ("news.broadcasted", "EventType.NEWS_BROADCASTED")
_REACTION_EVENT_TYPES = (
    "ai.commonbot.decision",
    "EventType.AI_COMMONBOT_DECISION",
    "trade.intent_submitted",
    "EventType.TRADE_INTENT_SUBMITTED",
)

#: Internal progress markers stored in the existing event store.  They are not
#: public news and are never broadcast; they only make retries and restarts
#: idempotent (same pattern as ``company_news`` disclosure markers).
SCENARIO_SETTLED_EVENT = "news.scenario.settled"
CHAIN_FINALIZED_EVENT = "news.chain.finalized"
CHAIN_NOTIFIED_EVENT = "news.chain.notified"
_PROGRESS_NAMESPACE = uuid5(NAMESPACE_URL, "ifrontier:world-news-progress")

NowKwargs = Callable[[Any, datetime], Dict[str, Any]]


def scenario_settled_event_id(card_id: str) -> UUID:
    return uuid5(_PROGRESS_NAMESPACE, f"scenario-settled:{card_id}")


def chain_finalized_event_id(chain_id: str) -> UUID:
    return uuid5(_PROGRESS_NAMESPACE, f"chain-finalized:{chain_id}")


def chain_notified_event_id(chain_id: str) -> UUID:
    return uuid5(_PROGRESS_NAMESPACE, f"chain-notified:{chain_id}")


def chain_broadcast_correlation_id(chain_id: str) -> UUID:
    return uuid5(_PROGRESS_NAMESPACE, f"chain-broadcast:{chain_id}")


def _payload_obj(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _row_to_event(row: Any, *, fallback_at: datetime) -> Optional[EventEnvelopeJson]:
    """Rebuild an event envelope from a raw ``events`` row for retry paths."""
    try:
        event_id = UUID(str(row["event_id"]))
        event_type = str(row["event_type"])
    except (KeyError, TypeError, ValueError):
        return None
    occurred_raw = row["occurred_at"] if "occurred_at" in row.keys() else None
    try:
        occurred_at = parse_time_utc(occurred_raw, name="occurred_at")
    except (TypeError, ValueError):
        occurred_at = fallback_at
    try:
        correlation_id = UUID(str(row["correlation_id"])) if row["correlation_id"] else None
    except (TypeError, ValueError):
        correlation_id = None
    try:
        actor = json.loads(row["actor_json"]) if row["actor_json"] else None
    except (TypeError, ValueError):
        actor = None
    return EventEnvelopeJson(
        event_id=event_id,
        event_type=event_type,
        occurred_at=occurred_at,
        correlation_id=correlation_id,
        causation_id=None,
        actor=actor if isinstance(actor, dict) else None,
        payload=_payload_obj(row["payload_json"]),
    )


def _find_broadcast_event_row(variant_id: str) -> Optional[Dict[str, Any]]:
    """Find the earliest committed broadcast event for one exact variant."""
    marks = ",".join("?" for _ in _BROADCAST_EVENT_TYPES)
    try:
        row = get_connection().execute(
            f"""
            SELECT event_id, event_type, occurred_at, correlation_id, causation_id,
                   actor_json, payload_json
            FROM events
            WHERE event_type IN ({marks})
              AND json_extract(payload_json, '$.variant_id') = ?
            ORDER BY occurred_at ASC, rowid ASC
            LIMIT 1
            """,
            (*_BROADCAST_EVENT_TYPES, str(variant_id)),
        ).fetchone()
    except Exception:
        return None
    return dict(row) if row is not None else None


def _count_bot_reactions(correlation_id: str | None) -> int:
    """How many bot decision/intent events exist for a broadcast correlation."""
    if not correlation_id:
        return 0
    marks = ",".join("?" for _ in _REACTION_EVENT_TYPES)
    try:
        row = get_connection().execute(
            f"SELECT COUNT(*) AS n FROM events WHERE correlation_id = ? "
            f"AND event_type IN ({marks})",
            (str(correlation_id), *_REACTION_EVENT_TYPES),
        ).fetchone()
    except Exception:
        return 0
    return int(row["n"]) if row is not None else 0


def _load_claimed_scenario_rows(limit: int) -> List[Dict[str, Any]]:
    """Claimed scenario cards without a settled marker (interrupted decisions)."""
    try:
        rows = get_connection().execute(
            """
            SELECT n.card_id, n.activated_at
            FROM news n
            WHERE n.variant_id IS NULL
              AND n.activated_at IS NOT NULL
              AND n.is_suppressed = 0
              AND n.scheduled_at IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM events e
                  WHERE e.event_type = ?
                    AND json_extract(e.payload_json, '$.card_id') = n.card_id
              )
            ORDER BY n.scheduled_at ASC, n.card_id ASC
            LIMIT ?
            """,
            (SCENARIO_SETTLED_EVENT, int(limit)),
        ).fetchall()
    except Exception:
        return []
    return [dict(row) for row in rows]


def _claim_is_stale(activated_at: Any) -> bool:
    """Whether an interrupted claim is old enough to be released safely.

    ``claim_scenario_card`` records a wall-clock timestamp.  A claim younger
    than the lease may belong to a tick that is still running in another
    process, so only stale claims are released.  ``IF_SCENARIO_CLAIM_STALE_SECONDS``
    tunes the lease (default 30s); the recovery only touches cards with no
    version and no outcome, whose only possible side effect is the claim row.
    """
    if not activated_at:
        return False
    try:
        raw = str(activated_at).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        claimed = datetime.fromisoformat(raw)
        if claimed.tzinfo is None:
            claimed = claimed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False
    try:
        lease = float(os.getenv("IF_SCENARIO_CLAIM_STALE_SECONDS") or "30")
    except ValueError:
        lease = 30.0
    lease = max(0.0, lease)
    return (datetime.now(timezone.utc) - claimed.astimezone(timezone.utc)).total_seconds() >= lease


def _scenario_variant_id(
    card_id: str,
    *,
    failure_text: str | None = None,
    author_id: str | None = None,
) -> str | None:
    """Pick the version a scenario resolution produced (success or alternative)."""
    try:
        rows = get_connection().execute(
            "SELECT variant_id, text, author_id FROM news "
            "WHERE card_id = ? AND variant_id IS NOT NULL "
            "ORDER BY rowid ASC",
            (str(card_id),),
        ).fetchall()
    except Exception:
        return None
    if not rows:
        return None
    if failure_text:
        for row in rows:
            if str(row["text"] or "") == str(failure_text):
                return str(row["variant_id"])
    if author_id:
        for row in rows:
            if str(row["author_id"] or "") == str(author_id):
                return str(row["variant_id"])
    return str(rows[0]["variant_id"])


def _find_omen_round_card(chain_id: str, round_at: datetime) -> Optional[Dict[str, Any]]:
    """Existing OMEN card for one chain round (idempotent retry after a crash)."""
    try:
        row = get_connection().execute(
            """
            SELECT card_id, truth_payload_json
            FROM news
            WHERE kind = 'OMEN'
              AND variant_id IS NULL
              AND json_extract(truth_payload_json, '$.chain_id') = ?
              AND json_extract(truth_payload_json, '$.omen_round') = ?
            ORDER BY rowid ASC
            LIMIT 1
            """,
            (str(chain_id), round_at.isoformat()),
        ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    card_id = str(row["card_id"])
    truth = _payload_obj(row["truth_payload_json"])
    try:
        variant_row = get_connection().execute(
            "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL "
            "ORDER BY rowid ASC LIMIT 1",
            (card_id,),
        ).fetchone()
    except Exception:
        variant_row = None
    return {
        "card_id": card_id,
        "variant_id": str(variant_row["variant_id"]) if variant_row else None,
        "truth": truth,
    }


def _find_chain_final_variant(conn: Any, major_card_id: str) -> Optional[str]:
    """Existing final version on a chain's major card (first emitted version)."""
    try:
        row = conn.execute(
            "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL "
            "ORDER BY rowid ASC LIMIT 1",
            (str(major_card_id),),
        ).fetchone()
    except Exception:
        return None
    return str(row["variant_id"]) if row is not None else None


def _load_progress_marker(conn: Any, event_id: UUID) -> Optional[Dict[str, Any]]:
    """Read a deterministic progress marker from the existing event store."""
    try:
        row = conn.execute(
            "SELECT payload_json FROM events WHERE event_id = ?", (str(event_id),)
        ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    return _payload_obj(row["payload_json"])


def _load_pending_chain_finalizations() -> List[Dict[str, Any]]:
    """Chains finalized atomically but not yet publicly notified/reconciled."""
    try:
        rows = get_connection().execute(
            "SELECT event_type, payload_json FROM events WHERE event_type IN (?, ?)",
            (CHAIN_FINALIZED_EVENT, CHAIN_NOTIFIED_EVENT),
        ).fetchall()
    except Exception:
        return []
    notified: set[str] = set()
    pending: List[Dict[str, Any]] = []
    for row in rows:
        payload = _payload_obj(row["payload_json"])
        chain_id = str(payload.get("chain_id") or "")
        if not chain_id:
            continue
        if row["event_type"] == CHAIN_NOTIFIED_EVENT:
            notified.add(chain_id)
        else:
            pending.append(payload)
    return [marker for marker in pending if str(marker.get("chain_id")) not in notified]


# --- Progress marker writers -------------------------------------------------


def append_scenario_settled(
    event_store: Any,
    card_id: str,
    outcome: str,
    variant_id: str | None = None,
    now: datetime | None = None,
) -> None:
    """Record the terminal decision marker used to bound crash recovery."""
    event = EventEnvelopeJson(
        event_id=scenario_settled_event_id(card_id),
        event_type=SCENARIO_SETTLED_EVENT,
        occurred_at=now or datetime.now(timezone.utc),
        correlation_id=None,
        causation_id=None,
        actor={"user_id": "system"},
        payload={"card_id": card_id, "outcome": outcome, "variant_id": variant_id},
    )
    try:
        event_store.append(event)
    except Exception:
        _log.warning("Failed to record scenario settled marker for %s", card_id)


def append_chain_notified(
    event_store: Any, chain_id: str, now: datetime | None = None
) -> None:
    """Record that a finalized chain has had its public notification step run."""
    event = EventEnvelopeJson(
        event_id=chain_notified_event_id(chain_id),
        event_type=CHAIN_NOTIFIED_EVENT,
        occurred_at=now or datetime.now(timezone.utc),
        correlation_id=None,
        causation_id=None,
        actor={"user_id": "system"},
        payload={"chain_id": chain_id},
    )
    try:
        event_store.append(event)
    except Exception:
        _log.warning("Failed to record chain notified marker for %s", chain_id)


# --- Scenario decision completion / recovery ---------------------------------


def _delivery_plan_controls(card_id: str, role: str) -> bool:
    """Whether the unified delivery boundary owns this card's public step."""
    try:
        from ifrontier.services import news_delivery

        return news_delivery.legacy_delivery_suppressed(str(card_id), role)
    except Exception:
        return False


async def prepare_delivery_plans() -> None:
    """Register authored ``success_criteria.delivery_plan`` before the tick."""
    try:
        from ifrontier.services import news_delivery

        await asyncio.to_thread(news_delivery.ensure_embedded_plans)
    except Exception:
        _log.exception("Embedded delivery plan registration failed")


async def try_exclusive_group_block(
    *, card_id: str, now: datetime, event_store: Any
) -> str:
    """Handle a pending exclusive-group sibling: ``not_blocked|blocked|claimed_elsewhere``."""
    try:
        from ifrontier.services import world_plot_instances as plot_instances

        blocker = await asyncio.to_thread(
            plot_instances.exclusive_group_blocker, str(card_id)
        )
    except Exception:
        return "not_blocked"
    if blocker is None:
        return "not_blocked"
    claimed = await asyncio.to_thread(news_db.claim_scenario_card, str(card_id))
    if not claimed:
        return "claimed_elsewhere"
    await asyncio.to_thread(
        plot_instances.cancel_for_exclusive_group,
        card_id=str(card_id),
        winner=blocker,
        now=now,
        event_store=event_store,
    )
    return "blocked"


async def broadcast_scenario_success(
    *,
    news: Any,
    runner: Any,
    now_kwargs: NowKwargs,
    card: Any,
    variant_id: str,
    now: datetime,
) -> List[Dict[str, Any]]:
    """Legacy success broadcast, skipped when a delivery plan owns this card."""
    events: List[Dict[str, Any]] = []
    if _delivery_plan_controls(str(card.card_id), "success"):
        return events
    if card.kind not in SCENARIO_BROADCAST_KINDS or not hasattr(news, "broadcast_variant"):
        return events
    _broadcasted, broadcast_ev = await asyncio.to_thread(
        news.broadcast_variant,
        variant_id=variant_id,
        channel="GLOBAL_MANDATORY",
        visibility_level="NORMAL",
        actor_id="system",
        **now_kwargs(news.broadcast_variant, now),
    )
    if broadcast_ev:
        events.append(broadcast_ev.model_dump(mode="json"))
        news_time.notify_broadcast_hooks(
            broadcast_event=broadcast_ev,
            delivered_count=int((broadcast_ev.payload or {}).get("delivered_count") or 0),
            now=now,
        )
        if runner is not None:
            if news_time.is_timed_mode():
                # timed: record the exposure and enqueue delayed judgments.
                news_time.schedule_broadcast_reactions(
                    runner, broadcast_event=broadcast_ev, now=now, force=True
                )
            else:
                for emergency_event in runner.maybe_react(
                    broadcast_event=broadcast_ev, force=True
                ):
                    events.append(emergency_event.model_dump(mode="json"))
    return events


async def advance_delivery_boundary(
    *, news: Any, event_store: Any, runner: Any, now: datetime
) -> Dict[str, Any]:
    """Run the unified delivery plans after scenario cards (worker thread)."""
    from ifrontier.services import news_delivery

    def _reactor(**kwargs: Any) -> Any:
        if "broadcast_event" in kwargs:
            return runner.maybe_react(broadcast_event=kwargs["broadcast_event"], force=True)
        return asyncio.run(
            runner.react_to_delivery(delivery_event=kwargs["delivery_event"])
        )

    # Let the timed enqueue adapter resolve the runner from this closure so
    # delivery plans enqueue delayed reactions instead of executing immediately.
    _reactor.__ifrontier_runner__ = runner  # type: ignore[attr-defined]

    def _advance() -> Dict[str, Any]:
        return news_delivery.advance_deliveries(
            now=now,
            event_store=event_store,
            news_service=news,
            reactor=_reactor if runner is not None else None,
        )

    try:
        return await asyncio.to_thread(_advance)
    except Exception:
        _log.exception("News delivery advancement step failed")
        return {
            "now": now.isoformat(),
            "plans": [],
            "delivered": [],
            "suppressed": [],
            "unfilled": [],
            "aborted": [],
            "events": [],
        }


async def advance_engine_deliveries(engine: Any, *, now: datetime) -> Dict[str, Any]:
    """Engine-bound adapter keeping the tick body compact."""
    return await advance_delivery_boundary(
        news=engine._news,
        event_store=engine._event_store,
        runner=engine._commonbot_emergency_runner,
        now=now,
    )


async def emit_scenario_failure(
    *,
    news: Any,
    event_store: Any,
    now_kwargs: NowKwargs,
    card: Any,
    failure_text: str | None,
    reason: str | None,
    now: datetime,
) -> List[Dict[str, Any]]:
    """Publish a legal alternative report (or suppress silently) once.

    Failure alternatives are broadcast under the same card id but never
    trigger the success bot reaction.
    """
    events: List[Dict[str, Any]] = []
    if failure_text:
        await asyncio.to_thread(news_db.mark_scenario_outcome, card.card_id, "FAILURE")
        variant_id, var_ev = await asyncio.to_thread(
            news.emit_variant,
            card_id=card.card_id,
            author_id=card.publisher_id or "system",
            text=failure_text,
            **now_kwargs(news.emit_variant, now),
        )
        events.append(var_ev.model_dump(mode="json"))
        if (
            card.kind in SCENARIO_BROADCAST_KINDS
            and hasattr(news, "broadcast_variant")
            and not _delivery_plan_controls(str(card.card_id), "failure")
        ):
            _, report = await asyncio.to_thread(
                news.broadcast_variant,
                variant_id=variant_id,
                channel="GLOBAL_MANDATORY",
                visibility_level="NORMAL",
                actor_id="system",
                **now_kwargs(news.broadcast_variant, now),
            )
            if report is not None:
                events.append(report.model_dump(mode="json"))
        await asyncio.to_thread(
            append_scenario_settled, event_store, card.card_id, "FAILURE", variant_id, now
        )
    else:
        await asyncio.to_thread(news_db.mark_scenario_outcome, card.card_id, "SUPPRESSED")
        await asyncio.to_thread(
            news_db.suppress_news, card.card_id, reason or "SCENARIO_FAILED"
        )
        await asyncio.to_thread(
            append_scenario_settled, event_store, card.card_id, "SUPPRESSED", None, now
        )
    _log.info("Scenario Card %s failed: %s", card.card_id, reason)
    return events


async def finish_scenario_publication(
    *,
    news: Any,
    runner: Any,
    now_kwargs: NowKwargs,
    card: Any,
    now: datetime,
    is_alternative: bool = False,
) -> List[Dict[str, Any]]:
    """Finish a decision interrupted after its version was written.

    Success publications broadcast once and run the common-bot reaction once
    (detected by existing events, never by re-running the decision).
    Alternative reports are broadcast once and never trigger bots.
    """
    events: List[Dict[str, Any]] = []
    failure_text = rules.failure_text_for_card(card) if is_alternative else None
    author_id = card.publisher_id or "system"
    variant_id = await asyncio.to_thread(
        _scenario_variant_id,
        card.card_id,
        failure_text=failure_text,
        author_id=author_id,
    )
    if not variant_id:
        _log.warning("Cannot recover scenario card %s: no version found", card.card_id)
        return events
    role = "failure" if is_alternative else "success"
    if (
        card.kind not in SCENARIO_BROADCAST_KINDS
        or not hasattr(news, "broadcast_variant")
        or _delivery_plan_controls(str(card.card_id), role)
    ):
        return events
    broadcast_row = await asyncio.to_thread(_find_broadcast_event_row, variant_id)
    broadcast_event: Optional[EventEnvelopeJson] = None
    if broadcast_row is None:
        _count, broadcast_event = await asyncio.to_thread(
            news.broadcast_variant,
            variant_id=variant_id,
            channel="GLOBAL_MANDATORY",
            visibility_level="NORMAL",
            actor_id="system",
            **now_kwargs(news.broadcast_variant, now),
        )
        if broadcast_event is not None:
            events.append(broadcast_event.model_dump(mode="json"))
            news_time.notify_broadcast_hooks(
                broadcast_event=broadcast_event,
                delivered_count=int(
                    (broadcast_event.payload or {}).get("delivered_count") or 0
                ),
                now=now,
            )
    else:
        broadcast_event = _row_to_event(broadcast_row, fallback_at=now)
    if is_alternative or broadcast_event is None:
        return events
    correlation = getattr(broadcast_event, "correlation_id", None)
    if correlation is None:
        return events
    if news_time.is_timed_mode():
        # Timed recovery must enqueue the reaction even when no decision event
        # exists yet; the stable dedupe key makes repeated recovery idempotent.
        if runner is not None:
            news_time.schedule_broadcast_reactions(
                runner, broadcast_event=broadcast_event, now=now, force=True
            )
        return events
    bot_count = await asyncio.to_thread(_count_bot_reactions, str(correlation))
    if bot_count == 0:
        reactions = runner.maybe_react(broadcast_event=broadcast_event, force=True)
        for reaction in reactions or []:
            events.append(reaction.model_dump(mode="json"))
    return events


async def recover_scenario_cards(
    *,
    news: Any,
    event_store: Any,
    runner: Any,
    now_kwargs: NowKwargs,
    now: datetime,
    limit: int,
) -> List[Dict[str, Any]]:
    """Converge interrupted scenario decisions without double publishing.

    * claimed with no version/outcome -> release only stale claims;
    * success version written but outcome missing -> mark success, finish;
    * outcome FAILURE without alternative version -> emit it once;
    * terminal but public broadcast/bot reaction missing -> finish once.
    """
    events: List[Dict[str, Any]] = []
    cap = max(1, int(limit))
    rows = await asyncio.to_thread(_load_claimed_scenario_rows, cap * 2)
    recovered = 0
    for row in rows:
        if recovered >= cap:
            break
        card_id = str(row.get("card_id") or "")
        if not card_id:
            continue
        try:
            card = await asyncio.to_thread(news_db.get_main_card, card_id)
            if card is None:
                continue
            state = await asyncio.to_thread(news_db.get_scenario_state, card_id) or {}
            outcome = str(state.get("scenario_outcome") or "").upper() or None
            has_variant = await asyncio.to_thread(news_db.has_variant, card_id)
            author_id = card.publisher_id or "system"
            variant_id = (
                await asyncio.to_thread(_scenario_variant_id, card_id, author_id=author_id)
                if has_variant
                else None
            )
            if outcome is None and not has_variant:
                if _claim_is_stale(row.get("activated_at")):
                    await asyncio.to_thread(news_db.release_scenario_card, card_id)
                    _log.info("Released stale scenario claim %s for retry", card_id)
                    recovered += 1
                continue
            if outcome is None and has_variant:
                await asyncio.to_thread(news_db.mark_scenario_outcome, card_id, "SUCCESS")
                events.extend(
                    await finish_scenario_publication(
                        news=news, runner=runner, now_kwargs=now_kwargs, card=card, now=now
                    )
                )
                await asyncio.to_thread(
                    append_scenario_settled,
                    event_store,
                    card_id,
                    "SUCCESS",
                    variant_id,
                    now,
                )
                recovered += 1
                continue
            if outcome in {"FAILURE", "SUPPRESSED"}:
                if not has_variant:
                    failure_text = (
                        rules.failure_text_for_card(card) if outcome == "FAILURE" else None
                    )
                    events.extend(
                        await emit_scenario_failure(
                            news=news,
                            event_store=event_store,
                            now_kwargs=now_kwargs,
                            card=card,
                            failure_text=failure_text,
                            reason="RECOVERED_FAILURE",
                            now=now,
                        )
                    )
                elif outcome == "FAILURE":
                    events.extend(
                        await finish_scenario_publication(
                            news=news,
                            runner=runner,
                            now_kwargs=now_kwargs,
                            card=card,
                            now=now,
                            is_alternative=True,
                        )
                    )
                    await asyncio.to_thread(
                        append_scenario_settled,
                        event_store,
                        card_id,
                        "FAILURE",
                        await asyncio.to_thread(
                            _scenario_variant_id,
                            card_id,
                            failure_text=rules.failure_text_for_card(card),
                            author_id=author_id,
                        ),
                        now,
                    )
                recovered += 1
                continue
            if outcome == "SUCCESS":
                events.extend(
                    await finish_scenario_publication(
                        news=news, runner=runner, now_kwargs=now_kwargs, card=card, now=now
                    )
                )
                await asyncio.to_thread(
                    append_scenario_settled,
                    event_store,
                    card_id,
                    "SUCCESS",
                    variant_id,
                    now,
                )
                recovered += 1
                continue
        except Exception:
            _log.exception("Failed to recover scenario card %s", card_id)
    return events


# --- Chain finalization / notification recovery ------------------------------


def finalize_chain_round(
    *,
    news: Any,
    event_store: Any,
    now_kwargs: NowKwargs,
    chain_id: str,
    major_card_id: str,
    kind: str,
    now: datetime,
    abort_probability: float,
    aborted: bool,
    final_text: str,
    theme: str | None,
    impact_map: Dict[str, Any] | None,
) -> Dict[str, Any]:
    """Atomically write the final version, resolution and truth events once.

    Broadcasting and bot reaction stay outside the transaction (they deliver
    to users and may place orders), and are tracked by the
    ``chain.finalized`` / ``chain.notified`` markers so an interrupted retry
    never re-announces or re-charges the event.
    """
    outcome = "ABORTED" if aborted else "RESOLVED"
    finalized_id = chain_finalized_event_id(chain_id)
    with transaction() as conn:
        conn.execute(
            "UPDATE news_chains SET grant_count = grant_count WHERE chain_id = ?",
            (chain_id,),
        )
        existing_marker = _load_progress_marker(conn, finalized_id)
        if existing_marker is not None:
            return {
                "already_finalized": True,
                "final_variant_id": str(existing_marker.get("final_variant_id") or ""),
                "outcome": str(existing_marker.get("outcome") or outcome),
                "events": [],
            }

        new_events: List[EventEnvelopeJson] = []
        existing_variant = _find_chain_final_variant(conn, major_card_id)
        if existing_variant is None:
            final_variant_id, final_variant_event = news.emit_variant(
                card_id=major_card_id,
                author_id="system",
                text=final_text,
                parent_variant_id=None,
                influence_cost=0.0,
                risk_roll={"abort_probability": abort_probability, "aborted": aborted},
                correlation_id=None,
                **now_kwargs(news.emit_variant, now),
            )
            new_events.append(final_variant_event)
        else:
            final_variant_id = existing_variant

        news_chain_db.resolve_chain(chain_id=chain_id, phase=outcome)

        final_truth: Dict[str, Any] = {
            "chain_id": chain_id,
            "kind": kind,
            "system_spawn": True,
            "outcome": outcome,
        }
        if theme:
            final_truth["theme"] = theme
        if impact_map:
            final_truth["impact_map"] = impact_map
        truth_env = EventEnvelope[NewsTruthRevealedPayload](
            event_id=uuid5(_PROGRESS_NAMESPACE, f"chain-truth:{chain_id}"),
            event_type=EventType.NEWS_TRUTH_REVEALED,
            occurred_at=now,
            correlation_id=chain_broadcast_correlation_id(chain_id),
            actor=EventActor(user_id="system"),
            payload=NewsTruthRevealedPayload(
                card_id=major_card_id,
                chain_id=chain_id,
                outcome=outcome,
                image_anchor_id=None,
                image_uri=None,
                truth_payload=final_truth,
                revealed_at=now,
            ),
        )
        truth_event = EventEnvelopeJson.from_envelope(truth_env)
        event_store.append(truth_event)
        new_events.append(truth_event)

        if aborted:
            aborted_env = EventEnvelope[NewsChainAbortedPayload](
                event_id=uuid5(_PROGRESS_NAMESPACE, f"chain-aborted:{chain_id}"),
                event_type=EventType.NEWS_CHAIN_ABORTED,
                occurred_at=now,
                correlation_id=chain_broadcast_correlation_id(chain_id),
                actor=EventActor(user_id="system"),
                payload=NewsChainAbortedPayload(
                    chain_id=chain_id,
                    major_card_id=major_card_id,
                    abort_reason="probabilistic_abort",
                    aborted_at=now,
                ),
            )
            aborted_event = EventEnvelopeJson.from_envelope(aborted_env)
            event_store.append(aborted_event)
            new_events.append(aborted_event)

        finalized_event = EventEnvelopeJson(
            event_id=finalized_id,
            event_type=CHAIN_FINALIZED_EVENT,
            occurred_at=now,
            correlation_id=chain_broadcast_correlation_id(chain_id),
            causation_id=None,
            actor={"user_id": "system"},
            payload={
                "chain_id": chain_id,
                "major_card_id": major_card_id,
                "kind": kind,
                "final_variant_id": final_variant_id,
                "outcome": outcome,
                "aborted": bool(aborted),
                "broadcast_required": kind in CHAIN_BROADCAST_KINDS,
            },
        )
        event_store.append(finalized_event)
    return {
        "already_finalized": False,
        "final_variant_id": final_variant_id,
        "outcome": outcome,
        "events": new_events,
    }


async def recover_chains(
    *,
    news: Any,
    event_store: Any,
    runner: Any,
    now_kwargs: NowKwargs,
    now: datetime,
) -> List[Dict[str, Any]]:
    """Finish public notification for chains finalized but interrupted later."""
    events: List[Dict[str, Any]] = []
    pending = await asyncio.to_thread(_load_pending_chain_finalizations)
    for marker in pending:
        chain_id = str(marker.get("chain_id") or "")
        final_variant_id = str(marker.get("final_variant_id") or "")
        kind = str(marker.get("kind") or "")
        if not chain_id or not final_variant_id:
            continue
        try:
            broadcast_required = (
                bool(marker.get("broadcast_required")) and kind in CHAIN_BROADCAST_KINDS
            )
            broadcast_row = await asyncio.to_thread(
                _find_broadcast_event_row, final_variant_id
            )
            broadcast_event: Optional[EventEnvelopeJson] = None
            if broadcast_row is not None:
                broadcast_event = _row_to_event(broadcast_row, fallback_at=now)
            elif broadcast_required and hasattr(news, "broadcast_variant"):
                _count, broadcast_event = await asyncio.to_thread(
                    news.broadcast_variant,
                    variant_id=final_variant_id,
                    channel="GLOBAL_MANDATORY",
                    visibility_level="NORMAL",
                    actor_id="system",
                    limit_users=5000,
                    correlation_id=chain_broadcast_correlation_id(chain_id),
                    **now_kwargs(news.broadcast_variant, now),
                )
                if broadcast_event is not None:
                    events.append(broadcast_event.model_dump(mode="json"))
                    news_time.notify_broadcast_hooks(
                        broadcast_event=broadcast_event,
                        delivered_count=int(
                            (broadcast_event.payload or {}).get("delivered_count") or 0
                        ),
                        now=now,
                    )
            if broadcast_required and broadcast_event is not None:
                correlation = getattr(broadcast_event, "correlation_id", None)
                if correlation is not None:
                    if news_time.is_timed_mode():
                        if runner is not None:
                            news_time.schedule_broadcast_reactions(
                                runner,
                                broadcast_event=broadcast_event,
                                now=now,
                                force=True,
                            )
                    else:
                        bot_count = await asyncio.to_thread(
                            _count_bot_reactions, str(correlation)
                        )
                        if bot_count == 0:
                            reactions = runner.maybe_react(
                                broadcast_event=broadcast_event, force=True
                            )
                            for reaction in reactions or []:
                                events.append(reaction.model_dump(mode="json"))
            await asyncio.to_thread(append_chain_notified, event_store, chain_id, now)
        except Exception:
            _log.exception("Failed to recover chain notification for %s", chain_id)
    return events
