"""Queue-level tests for the room-clock news time queue (M1).

Fast, service-level coverage of enqueue/dedupe/ordering/defer/retry/expiry/
pause/stale-claim/batch-limit semantics.  The real room + real matching +
HTTP coverage lives in ``test_news_time_m1.py`` (see ``news_time_support``).
"""
from __future__ import annotations

import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ifrontier.app import room_meta
from ifrontier.infra.sqlite import db
from ifrontier.infra.sqlite import news_time as time_db
from ifrontier.infra.sqlite.db import close_connection, get_connection, room_id_var
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.services import news_time

EPOCH = datetime(2026, 1, 2, 0, 0, 0, tzinfo=timezone.utc)
KIND = "TEST_TIME_KIND"
COMMON = news_time.KIND_REACTION_BOT_BROADCAST


def _t(seconds: int | float) -> datetime:
    return EPOCH + timedelta(seconds=seconds)


@pytest.fixture
def queue_room(tmp_path, monkeypatch):
    room_id = f"news-time-queue-{uuid4().hex[:10]}"
    monkeypatch.setattr(db, "_get_db_path", lambda rid: tmp_path / f"{rid}.db")
    monkeypatch.setattr(room_meta, "get_room_meta_path", lambda rid: tmp_path / f"{rid}-meta.json")
    monkeypatch.setenv("IF_GAME_TIME_ENABLED", "true")
    monkeypatch.setenv("IF_GAME_EPOCH_UTC", EPOCH.isoformat())
    monkeypatch.setenv("IF_SECONDS_PER_GAME_DAY", "120")
    monkeypatch.setenv("IF_GAME_TIME_SPEED_MULTIPLIER", "1")
    monkeypatch.setenv("IF_HOLIDAY_EVERY_DAYS", "0")
    monkeypatch.setenv("IF_HOLIDAY_LENGTH_DAYS", "0")
    monkeypatch.setenv("IF_GAME_NOW_UTC", EPOCH.isoformat())
    monkeypatch.setenv("IF_NEWS_TIMING_MODE", "timed")
    monkeypatch.delenv("IF_GAME_TIME_PAUSED", raising=False)
    monkeypatch.delenv("IF_NEWS_REACTION_EXPIRY_SECONDS", raising=False)
    monkeypatch.delenv("IF_NEWS_TASK_BATCH_LIMIT", raising=False)
    monkeypatch.delenv("IF_NEWS_TASK_LEASE_SECONDS", raising=False)
    monkeypatch.delenv("IF_NEWS_TASK_RETRY_DELAY_SECONDS", raising=False)
    monkeypatch.delenv("IF_NEWS_TASK_MAX_ATTEMPTS", raising=False)
    room_meta.create_or_update_room_meta(room_id=room_id, player_id="user:alice", name="queue")
    token = room_id_var.set(room_id)
    # Preserve production registered handlers/hooks (M2/M3 modules may have
    # registered at import); only restore the snapshot after each test so this
    # fixture never wipes another module's queue wiring.
    handlers_before = news_time.registered_handlers()
    hooks_before = (
        list(news_time._DELIVERY_HOOKS),
        list(news_time._BROADCAST_HOOKS),
        list(news_time._TICK_HOOKS),
    )
    try:
        init_schema()
        time_db.ensure_schema()
        yield room_id
    finally:
        news_time._HANDLERS.clear()
        news_time._HANDLERS.update(handlers_before)
        news_time._DELIVERY_HOOKS[:] = hooks_before[0]
        news_time._BROADCAST_HOOKS[:] = hooks_before[1]
        news_time._TICK_HOOKS[:] = hooks_before[2]
        close_connection(room_id)
        room_id_var.reset(token)


def _set_now(monkeypatch, seconds: float) -> None:
    monkeypatch.setenv("IF_GAME_NOW_UTC", _t(seconds).isoformat())


# --- 1. enqueue idempotency / due ordering / handler outcome -----------------


def test_enqueue_is_idempotent_and_process_runs_once(queue_room, monkeypatch):
    calls: list[str] = []

    def handler(task, now):
        calls.append(task["task_id"])
        return {"status": "DONE", "outcome": "OK", "events": [{"event_type": "x.test"}]}

    first, created = news_time.enqueue_task(
        kind=KIND, dedupe_key="k1", now=_t(0), delay_seconds=10, payload={"a": 1}
    )
    again, created_again = news_time.enqueue_task(
        kind=KIND, dedupe_key="k1", now=_t(5), delay_seconds=99, payload={"a": 2}
    )
    assert created is True and created_again is False
    assert again["task_id"] == first["task_id"]
    assert again["due_at"] == first["due_at"] == _t(10).isoformat()
    assert again["payload"] == {"a": 1}

    early = news_time.process_due_tasks(now=_t(9), handlers={KIND: handler})
    assert early["claimed"] == 0 and calls == []
    assert news_time.pending_due_count(now=_t(9)) == 0

    due = news_time.process_due_tasks(now=_t(10), handlers={KIND: handler})
    assert due["claimed"] == 1 and due["completed"] == 1
    assert calls == [first["task_id"]]
    assert due["events"] == [{"event_type": "x.test"}]
    task = news_time.get_task(first["task_id"])
    assert task["status"] == "DONE"
    assert task["result"]["outcome"] == "OK"
    assert task["completed_at"] == _t(10).isoformat()

    # Re-running at the same or later instant never executes a DONE task again.
    replay = news_time.process_due_tasks(now=_t(50), handlers={KIND: handler})
    assert replay["claimed"] == 0 and calls == [first["task_id"]]


def test_same_instant_order_is_stable_by_due_at_then_rowid(queue_room, monkeypatch):
    order: list[str] = []
    news_time.register_handler(KIND, lambda task, now: order.append(task["dedupe_key"]) or {})
    for key in ("b", "a", "c"):
        news_time.enqueue_task(kind=KIND, dedupe_key=key, due_at=_t(10), now=_t(0))
    news_time.enqueue_task(kind=KIND, dedupe_key="early", due_at=_t(5), now=_t(0))
    result = news_time.process_due_tasks(now=_t(10))
    assert result["completed"] == 4
    assert order == ["early", "b", "a", "c"]


# --- 2. phase ordering: send/deliver/decide before reactions ----------------


def test_non_reaction_tasks_run_before_reaction_tasks_in_same_tick(queue_room):
    order: list[str] = []
    news_time.enqueue_task(
        kind=COMMON, dedupe_key="react", due_at=_t(0), now=_t(0)
    )
    news_time.enqueue_task(
        kind="NEWS_PROPAGATION_DELIVER", dedupe_key="deliver", due_at=_t(0), now=_t(0)
    )
    news_time.enqueue_task(
        kind="NEWS_PROMOTION_BATCH", dedupe_key="promo", due_at=_t(0), now=_t(0)
    )
    handlers = {
        COMMON: lambda task, now: order.append(task["dedupe_key"]) or {},
        "NEWS_PROPAGATION_DELIVER": lambda task, now: order.append(task["dedupe_key"]) or {},
        "NEWS_PROMOTION_BATCH": lambda task, now: order.append(task["dedupe_key"]) or {},
    }
    result = news_time.process_due_tasks(now=_t(0), handlers=handlers)
    assert result["completed"] == 3
    assert order == ["deliver", "promo", "react"]


def test_reaction_share_is_reserved_when_deliveries_backlogged(queue_room):
    """A stream of due delivery work must not starve due reaction tasks."""
    order: list[str] = []
    for i in range(12):
        news_time.enqueue_task(
            kind="NEWS_PROPAGATION_DELIVER", dedupe_key=f"d{i}", due_at=_t(0), now=_t(0)
        )
    news_time.enqueue_task(kind=COMMON, dedupe_key="r0", due_at=_t(0), now=_t(0))
    handlers = {
        COMMON: lambda task, now: order.append("r") or {},
        "NEWS_PROPAGATION_DELIVER": lambda task, now: order.append("d") or {},
    }
    result = news_time.process_due_tasks(now=_t(0), handlers=handlers, limit=6)
    assert result["completed"] == 6
    assert order.count("r") >= 1
    assert order[-1] == "r"  # reaction phase runs after send/deliver work


# --- 3. DEFER (e.g. closed market) reschedules without consuming attempts -----


def test_defer_reschedules_and_executes_once_at_new_due(queue_room, monkeypatch):
    calls: list[datetime] = []

    def handler(task, now):
        calls.append(now)
        if len(calls) == 1:
            return {"status": "DEFERRED", "due_at": _t(130).isoformat(), "reason": "MARKET_CLOSED"}
        return {"status": "DONE", "outcome": "TRADED"}

    task, _ = news_time.enqueue_task(
        kind="NEWS_PROPAGATION_DELIVER", dedupe_key="defer", now=_t(0), delay_seconds=10
    )
    first = news_time.process_due_tasks(now=_t(10), handlers={"NEWS_PROPAGATION_DELIVER": handler})
    assert first["deferred"] == 1 and first["completed"] == 0
    stored = news_time.get_task(task["task_id"])
    assert stored["status"] == "PENDING"
    assert stored["due_at"] == _t(130).isoformat()
    assert stored["attempts"] == 0  # deferral never consumes attempts
    assert stored["result"]["reason"] == "MARKET_CLOSED"

    # Not due at the old instant anymore.
    mid = news_time.process_due_tasks(now=_t(100), handlers={"NEWS_PROPAGATION_DELIVER": handler})
    assert mid["claimed"] == 0
    done = news_time.process_due_tasks(now=_t(130), handlers={"NEWS_PROPAGATION_DELIVER": handler})
    assert done["completed"] == 1
    assert calls == [_t(10), _t(130)]
    assert news_time.get_task(task["task_id"])["status"] == "DONE"


# --- 4. failure retry / max attempts / explicit expiry ------------------------


def test_failure_retries_then_succeeds_without_duplicate_side_effects(queue_room):
    attempts: list[int] = []

    def handler(task, now):
        attempts.append(int(task["attempts"]))
        if len(attempts) < 3:
            raise RuntimeError(f"boom-{len(attempts)}")
        return {"status": "DONE", "outcome": "ORDERED", "orders": 1}

    task, _ = news_time.enqueue_task(
        kind=COMMON, dedupe_key="retry", now=_t(0), delay_seconds=10
    )
    first = news_time.process_due_tasks(now=_t(10), handlers={COMMON: handler})
    assert first["failed"] == 0 and first["completed"] == 0
    entry = first["processed"][0]
    assert entry["outcome"] == "RETRY" and entry["retry_at"] == _t(12).isoformat()
    stored = news_time.get_task(task["task_id"])
    assert stored["status"] == "PENDING" and stored["attempts"] == 1
    assert "boom-1" in (stored["last_error"] or "")

    second = news_time.process_due_tasks(now=_t(12), handlers={COMMON: handler})
    assert second["processed"][0]["outcome"] == "RETRY"
    third = news_time.process_due_tasks(now=_t(14), handlers={COMMON: handler})
    assert third["completed"] == 1 and third["failed"] == 0
    assert attempts == [1, 2, 3]
    assert news_time.get_task(task["task_id"])["result"]["outcome"] == "ORDERED"

    replay = news_time.process_due_tasks(now=_t(60), handlers={COMMON: handler})
    assert replay["claimed"] == 0 and attempts == [1, 2, 3]


def test_failure_after_max_attempts_is_failed(queue_room, monkeypatch):
    monkeypatch.setenv("IF_NEWS_TASK_MAX_ATTEMPTS", "2")
    calls = 0

    def handler(task, now):
        nonlocal calls
        calls += 1
        raise RuntimeError("always")

    news_time.enqueue_task(kind=COMMON, dedupe_key="fail", now=_t(0), delay_seconds=5)
    news_time.process_due_tasks(now=_t(5), handlers={COMMON: handler})
    result = news_time.process_due_tasks(now=_t(7), handlers={COMMON: handler})
    assert result["failed"] == 1
    assert calls == 2
    assert news_time.get_task_by_dedupe("fail")["status"] == "FAILED"
    news_time.process_due_tasks(now=_t(50), handlers={COMMON: handler})
    assert calls == 2


def test_expired_task_is_missed_without_running_handler(queue_room):
    calls: list[str] = []
    task, _ = news_time.enqueue_task(
        kind="NEWS_INSPECTION_COMPLETE",
        dedupe_key="exp",
        now=_t(0),
        delay_seconds=10,
        expires_at=_t(20),
    )
    # Deadline passes before the task is ever due-processed.
    result = news_time.process_due_tasks(
        now=_t(20),
        handlers={"NEWS_INSPECTION_COMPLETE": lambda task, now: calls.append("x") or {}},
    )
    assert result["expired"] == 1 and calls == []
    stored = news_time.get_task(task["task_id"])
    assert stored["status"] == "EXPIRED"
    assert stored["result"]["missed"] is True
    assert result["processed"][0]["outcome"] == "EXPIRED"

    # Expiry is inclusive of the deadline instant and never revives.
    news_time.process_due_tasks(
        now=_t(30),
        handlers={"NEWS_INSPECTION_COMPLETE": lambda task, now: calls.append("x") or {}},
    )
    assert calls == []


def test_handler_returning_missed_completes_as_missed(queue_room):
    task, _ = news_time.enqueue_task(kind=COMMON, dedupe_key="miss", now=_t(0), delay_seconds=5)
    result = news_time.process_due_tasks(
        now=_t(5),
        handlers={COMMON: lambda task, now: {"status": "MISSED", "outcome": "SKIPPED_ATTENTION"}},
    )
    assert result["completed"] == 1
    stored = news_time.get_task(task["task_id"])
    assert stored["status"] == "DONE"
    assert stored["result"]["status"] == "MISSED"
    assert result["processed"][0]["outcome"] == "MISSED"


# --- 5. pause freezes the queue; resume processes due work exactly once -------


def test_pause_freezes_due_tasks_and_resume_processes_once(queue_room, monkeypatch):
    calls: list[str] = []

    def handler(task, now):
        calls.append(task["dedupe_key"])
        return {"status": "DONE"}

    news_time.enqueue_task(kind=COMMON, dedupe_key="paused-task", now=_t(0), delay_seconds=10)
    monkeypatch.setenv("IF_GAME_TIME_PAUSED", "true")
    # Even a much later explicit now must not drain/expire the queue while paused.
    paused = news_time.process_due_tasks(now=_t(500), handlers={COMMON: handler})
    assert paused["paused"] is True
    assert paused["claimed"] == 0 and paused["expired"] == 0 and calls == []
    assert news_time.pending_due_count(now=_t(500)) == 0
    stored = news_time.get_task_by_dedupe("paused-task")
    assert stored["status"] == "PENDING" and stored["attempts"] == 0

    monkeypatch.delenv("IF_GAME_TIME_PAUSED", raising=False)
    assert news_time.pending_due_count(now=_t(500)) == 1
    resumed = news_time.process_due_tasks(now=_t(500), handlers={COMMON: handler})
    assert resumed["completed"] == 1 and calls == ["paused-task"]
    again = news_time.process_due_tasks(now=_t(501), handlers={COMMON: handler})
    assert again["claimed"] == 0 and calls == ["paused-task"]


# --- 6. stale claimed lease recovery + bounded batches -----------------------


def test_stale_claimed_task_is_reclaimed_after_lease(queue_room, monkeypatch):
    calls: list[int] = []
    task, _ = news_time.enqueue_task(kind=KIND, dedupe_key="crash", now=_t(0), delay_seconds=0)
    # Simulate a worker that claimed the task and crashed before completing.
    claimed = time_db.claim_task(task["task_id"], now=_t(0))
    assert claimed is not None and claimed["status"] == "CLAIMED" and claimed["attempts"] == 1

    # Within the lease: not due.
    early = news_time.process_due_tasks(now=_t(10), handlers={KIND: lambda t, n: calls.append(1) or {}})
    assert early["claimed"] == 0
    # After the 30s lease: reclaimed and executed once; attempts not double-bumped.
    late = news_time.process_due_tasks(now=_t(31), handlers={KIND: lambda t, n: calls.append(1) or {}})
    assert late["completed"] == 1 and calls == [1]
    stored = news_time.get_task(task["task_id"])
    assert stored["attempts"] == 1 and stored["status"] == "DONE"


def test_claim_refuses_task_rescheduled_past_claim_instant(queue_room):
    """A worker holding a stale due-list must not claim a task retried later.

    Concurrency regression: worker A lists a task due at T, worker B claims it,
    fails and reschedules it to T+5, then worker A's ``claim_task(now=T)`` must
    not grab the PENDING row early (it would run/completed the retry with the
    old timestamp and violate the retry schedule).
    """
    task, _ = news_time.enqueue_task(
        kind=KIND, dedupe_key="resched-race", due_at=_t(0), now=_t(0)
    )
    stale_before = _t(0 - 30)
    listed = time_db.list_due_tasks(_t(0), stale_before=stale_before)
    assert [row["task_id"] for row in listed] == [task["task_id"]]

    # Worker B fails the first attempt and schedules a retry at +5.
    claimed = time_db.claim_task(task["task_id"], now=_t(0), stale_before=stale_before)
    assert claimed is not None and claimed["attempts"] == 1
    assert time_db.fail_task(
        task["task_id"], now=_t(0), error="boom", retry_at=_t(5)
    )
    # Worker A's stale claim attempt at T must lose; at T+5 it succeeds.
    assert (
        time_db.claim_task(task["task_id"], now=_t(0), stale_before=stale_before)
        is None
    )
    assert (
        time_db.claim_task(task["task_id"], now=_t(0), stale_before=None) is None
    )
    stored = news_time.get_task(task["task_id"])
    assert stored["status"] == "PENDING" and stored["attempts"] == 1
    retried = time_db.claim_task(task["task_id"], now=_t(5), stale_before=stale_before)
    assert retried is not None and retried["attempts"] == 2
    completed = time_db.complete_task(
        task["task_id"], now=_t(5), result={"status": "DONE", "outcome": "RETRIED"}
    )
    assert completed is True
    stored = news_time.get_task(task["task_id"])
    assert stored["status"] == "DONE" and stored["completed_at"] == _t(5).isoformat()


def test_batch_limit_bounds_one_round_and_reports_backlog(queue_room):
    seen: list[str] = []
    for i in range(7):
        news_time.enqueue_task(kind=KIND, dedupe_key=f"b{i}", now=_t(0), delay_seconds=0)
    result = news_time.process_due_tasks(
        now=_t(0), handlers={KIND: lambda t, n: seen.append(t["dedupe_key"]) or {}}, limit=3
    )
    assert result["claimed"] == 3 and result["completed"] == 3
    assert result["backlog"]["pending"] == 4 and result["backlog"]["due"] == 4
    assert seen == ["b0", "b1", "b2"]
    rest = news_time.process_due_tasks(
        now=_t(0), handlers={KIND: lambda t, n: seen.append(t["dedupe_key"]) or {}}, limit=100
    )
    assert rest["completed"] == 4 and rest["backlog"]["pending"] == 0
    assert seen == [f"b{i}" for i in range(7)]


def test_unhandled_kind_is_not_lost(queue_room):
    task, _ = news_time.enqueue_task(kind="NEWS_UNKNOWN_FUTURE", dedupe_key="u1", now=_t(0), due_at=_t(0))
    result = news_time.process_due_tasks(now=_t(0), handlers={})
    assert result["unhandled"] == 1
    stored = news_time.get_task(task["task_id"])
    assert stored["status"] == "PENDING" and stored["attempts"] == 0
    assert stored["result"]["reason"] == "NO_HANDLER"


# --- 7. deterministic delay sampling & explicit-now anchoring ----------------


def test_sample_delay_is_deterministic_and_configured(monkeypatch):
    monkeypatch.delenv("IF_NEWS_BOT_REACTION_DELAY_MIN", raising=False)
    monkeypatch.delenv("IF_NEWS_BOT_REACTION_DELAY_MAX", raising=False)
    monkeypatch.delenv("IF_NEWS_BOT_SLOW_REACTION_DELAY_MIN", raising=False)
    monkeypatch.delenv("IF_NEWS_BOT_SLOW_REACTION_DELAY_MAX", raising=False)
    monkeypatch.delenv("IF_NEWS_PROMOTE_FIRST_DELAY_MIN", raising=False)
    monkeypatch.delenv("IF_NEWS_PROMOTE_FIRST_DELAY_MAX", raising=False)
    monkeypatch.delenv("IF_NEWS_PROMOTE_BATCH_INTERVAL_MIN", raising=False)
    monkeypatch.delenv("IF_NEWS_PROMOTE_BATCH_INTERVAL_MAX", raising=False)
    samples = [news_time.sample_delay(COMMON, "seed:1") for _ in range(10)]
    assert len(set(samples)) == 1 and 12 <= samples[0] <= 24
    slow = [news_time.sample_delay(COMMON, "seed:1", slow=True) for _ in range(5)]
    assert len(set(slow)) == 1 and 28 <= slow[0] <= 55
    firsts = [news_time.sample_delay("NEWS_PROMOTION_BATCH", "seed:1", batch_index=0) for _ in range(5)]
    assert len(set(firsts)) == 1 and 6 <= firsts[0] <= 10
    later = [news_time.sample_delay("NEWS_PROMOTION_BATCH", "seed:1", batch_index=1) for _ in range(5)]
    assert len(set(later)) == 1 and 12 <= later[0] <= 20
    # A different seed changes the draw across a reasonable sample.
    draws = {
        news_time.sample_delay(COMMON, f"seed:{i}")
        for i in range(40)
    }
    assert len(draws) > 1 and min(draws) >= 12 and max(draws) <= 24

    monkeypatch.setenv("IF_NEWS_BOT_REACTION_DELAY_MIN", "30")
    monkeypatch.setenv("IF_NEWS_BOT_REACTION_DELAY_MAX", "40")
    assert 30 <= news_time.sample_delay(COMMON, "seed:1") <= 40
    # Invalid range falls back to defaults instead of producing nonsense.
    monkeypatch.setenv("IF_NEWS_BOT_REACTION_DELAY_MIN", "50")
    monkeypatch.setenv("IF_NEWS_BOT_REACTION_DELAY_MAX", "10")
    assert 12 <= news_time.sample_delay(COMMON, "seed:1") <= 24


def test_enqueue_reactor_anchors_due_time_on_event_occurred_at(queue_room, monkeypatch):
    """Explicit ``now`` ticks must not shift delayed work by wall/economic now."""
    from ifrontier.domain.events.envelope import EventEnvelopeJson

    class _FakeRunner:
        _cohorts = []

    monkeypatch.setenv("IF_GAME_NOW_UTC", _t(500).isoformat())
    reactor = news_time.enqueue_reactor(_FakeRunner())
    event = EventEnvelopeJson(
        event_id=uuid4(),
        event_type="news.delivered",
        occurred_at=_t(10),
        payload={
            "delivery_id": "d-1",
            "card_id": "c-1",
            "variant_id": "v-1",
            "to_player_id": "bot:ret:1",
            "from_actor_id": "system",
            "visibility_level": "NORMAL",
            "delivery_reason": "PAID_PROMOTION",
            "delivered_at": _t(10).isoformat(),
        },
    )
    # Fake runner has no cohorts => no bots; add one so a task is enqueued.
    _FakeRunner._cohorts = [
        type("C", (), {"cohort_id": "ret_fast_1", "account_id": "bot:ret:1", "persona": "retail"})()
    ]
    reactor = news_time.enqueue_reactor(_FakeRunner())
    reactor(delivery_event=event)
    task = news_time.get_task_by_dedupe("reaction:bot:delivery:v-1:bot:ret:1")
    assert task is not None
    due = datetime.fromisoformat(task["due_at"])
    # Base is the event's room time (10), not economic_now (500).
    assert _t(10 + 12) <= due <= _t(10 + 24)
    assert task["expires_at"] is None  # no automatic expiry by default


def test_reaction_tasks_have_no_default_expiry_so_closed_market_does_not_expire(queue_room, monkeypatch):
    from ifrontier.domain.events.envelope import EventEnvelopeJson

    class _Runner:
        _cohorts = [
            type("C", (), {"cohort_id": "ret_fast_1", "account_id": "bot:ret:1", "persona": "retail"})()
        ]

    event = EventEnvelopeJson(
        event_id=uuid4(),
        event_type="news.broadcasted",
        occurred_at=_t(0),
        payload={
            "broadcast_id": "b-1",
            "card_id": "c-1",
            "variant_id": "v-1",
            "channel": "GLOBAL_MANDATORY",
            "delivered_count": 1,
            "broadcasted_at": _t(0).isoformat(),
        },
    )
    specs = news_time.schedule_broadcast_reactions(
        _Runner(), broadcast_event=event, now=_t(0), force=True
    )
    assert len(specs) == 1
    assert specs[0]["expires_at"] is None
    assert specs[0]["dedupe_key"] == "reaction:bot:broadcast:v-1:ret_fast_1"


def test_explicit_now_differs_from_economic_now(queue_room, monkeypatch):
    """Enqueue/due processing use the room clock supplied, not the env snapshot."""
    seen: list[str] = []
    monkeypatch.setenv("IF_GAME_NOW_UTC", _t(999).isoformat())
    task, _ = news_time.enqueue_task(
        kind=KIND, dedupe_key="explicit", due_at=_t(20), now=_t(10)
    )
    assert task["due_at"] == _t(20).isoformat()
    assert task["created_at"] == _t(10).isoformat()
    not_due = news_time.process_due_tasks(now=_t(19), handlers={KIND: lambda t, n: seen.append("x") or {}})
    assert not_due["claimed"] == 0
    due = news_time.process_due_tasks(now=_t(20), handlers={KIND: lambda t, n: seen.append("x") or {}})
    assert due["completed"] == 1 and seen == ["x"]


def test_delivery_hook_and_broadcast_hook_are_isolated(queue_room):
    seen: list[tuple[str, str]] = []

    def bad_hook(**kwargs):
        seen.append(("bad", "called"))
        raise RuntimeError("hook failure must not propagate")

    def good(**kwargs):
        seen.append(("good", kwargs.get("delivery_event") is not None and "delivery" or "broadcast"))

    news_time.register_delivery_hook(bad_hook)
    news_time.register_delivery_hook(good)
    news_time.notify_delivery_hooks(delivery_event={"x": 1}, receipt={}, now=_t(0))
    assert seen == [("bad", "called"), ("good", "delivery")]

    seen.clear()
    news_time.register_broadcast_hook(good)
    news_time.notify_broadcast_hooks(broadcast_event={"x": 1}, delivered_count=2, now=_t(0))
    assert seen == [("good", "broadcast")]


# --- 8. production handler registration / default_handlers merge -------------


def test_default_handlers_merge_registered_and_production_modules(queue_room):
    """The tick's default handler map includes every production task owner."""
    import importlib

    class _Runner:
        pass

    handlers = news_time.default_handlers(_Runner())
    registry = news_time.registered_handlers()
    assert set(news_time.REACTION_KINDS) <= set(handlers)

    # M2-A registers its forward/deliver handlers via ``register_handler`` on
    # import; M3 modules expose ``TIME_TASK_HANDLERS``.  In a milestone-isolated
    # checkout those modules may be absent, so only assert what is installed.
    propagation = None
    try:
        propagation = importlib.import_module("ifrontier.services.news_propagation")
    except Exception:
        propagation = None
    registry = news_time.registered_handlers()
    if propagation is not None and callable(
        getattr(propagation, "_handle_forward_task", None)
    ):
        assert (
            "NEWS_PROPAGATION_FORWARD" in registry
            or "NEWS_PROPAGATION_FORWARD" in handlers
        ), sorted(registry)
        assert (
            "NEWS_PROPAGATION_DELIVER" in registry
            or "NEWS_PROPAGATION_DELIVER" in handlers
        ), sorted(registry)
    handlers = news_time.default_handlers(_Runner())
    for module_name, kind in (
        ("ifrontier.services.news_promotion", "NEWS_PROMOTION_BATCH"),
        ("ifrontier.services.news_suppression", "NEWS_ECONOMY_RELEASE"),
    ):
        try:
            module = importlib.import_module(module_name)
        except Exception:
            continue
        if isinstance(getattr(module, "TIME_TASK_HANDLERS", None), dict):
            assert kind in handlers, (kind, sorted(handlers))

    # A module registering directly is merged by the production tick's
    # ``process_due_tasks(handlers=default_handlers(runner))`` call.
    marker: list[str] = []
    news_time.register_handler("TEST_REGISTERED_KIND", lambda task, now: marker.append(task["kind"]) or {})
    handlers = news_time.default_handlers(_Runner())
    assert "TEST_REGISTERED_KIND" in news_time.registered_handlers()
    task, _ = news_time.enqueue_task(
        kind="TEST_REGISTERED_KIND", dedupe_key="registered-1", now=_t(0), due_at=_t(0)
    )
    result = news_time.process_due_tasks(now=_t(0), handlers=handlers)
    assert result["completed"] == 1 and marker == ["TEST_REGISTERED_KIND"]
    assert news_time.get_task(task["task_id"])["status"] == "DONE"
