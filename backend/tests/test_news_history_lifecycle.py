"""Read-only lifecycle tests: flash / natural / read protection / action /
business deadlines / fact states.  No news, trade, contract or fact is changed
by a lifecycle read."""
from __future__ import annotations

import json
from datetime import timedelta

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services import news_lifecycle as lc
from news_history_support import START, history_env  # noqa: F401


def _counts():
    conn = get_connection()
    tables = ("news", "news_deliveries", "events", "world_fact_records", "world_fact_publications")
    return {t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]) for t in tables}


def test_flash_natural_and_read_protection_windows(history_env):
    w = history_env
    w.set_now(START)
    card, root = w.emit_card("user:bob", "海缆主干未断，支线抢修中", symbols=("AAA",))
    # Root material is emitted at START; alice receives at START+10.
    w.advance(10)
    deliv = w.deliver(root, "user:alice")
    assert deliv

    # t+20: flash and natural both active.
    w.set_now(START + timedelta(seconds=20))
    res = lc.evaluate_variant_lifecycle(root, observer="user:alice", now=w.now)
    assert res is not None
    assert res["flash"]["active"] is True
    assert res["natural"]["active"] is True
    assert res["read_protection"]["active"] is True
    assert res["read_protection"]["display_only"] is True
    assert res["raw_date"] == START.isoformat()
    assert res["first_received_at"] == (START + timedelta(seconds=10)).isoformat()
    assert res["retained"] is True and res["deleted"] is False

    # t+95: flash closed, natural still open, read protection over.
    w.set_now(START + timedelta(seconds=95))
    res = lc.evaluate_variant_lifecycle(root, observer="user:alice", now=w.now)
    assert res["flash"]["active"] is False
    assert res["natural"]["active"] is True
    assert res["read_protection"]["active"] is False
    assert res["archived"] is False
    assert res["old_news"] is False

    # t+181: natural window closed; the exact boundary t+180 is already closed.
    w.set_now(START + timedelta(seconds=180))
    res = lc.evaluate_variant_lifecycle(root, observer="user:alice", now=w.now)
    assert res["natural"]["active"] is False
    assert res["flash"]["active"] is False
    assert res["archived"] is True
    assert res["is_old"] is True
    assert res["old_news"] is False  # arrived inside the natural window
    assert lc.is_natural_forward_allowed(root, now=w.now) is False
    assert lc.is_natural_forward_allowed(root, now=START + timedelta(seconds=179)) is True


def test_late_counter_evidence_gets_read_protection_but_not_longer_deadlines(history_env):
    w = history_env
    w.set_now(START)
    _card, root = w.emit_card("user:bob", "银行尚未暂停兑付", symbols=("AAA",))
    w.deliver(root, "user:alice")
    # A correction/counter version is emitted at t+80 and reaches alice at t+89.
    w.advance(80)
    counter = w.derive(root, "user:bob", "更正：银行已经暂停兑付", at=START + timedelta(seconds=80))
    w.set_now(START + timedelta(seconds=89))
    w.deliver(counter, "user:alice")

    # At t+91 the flash is over (90 s after the root), but the late arrival is
    # still protected for 15 s from its own first receipt (until t+104).
    w.set_now(START + timedelta(seconds=91))
    res = lc.evaluate_variant_lifecycle(
        counter,
        observer="user:alice",
        now=w.now,
        action_deadline=START + timedelta(seconds=95),
        reaction_delay_seconds=0,
    )
    assert res["flash"]["active"] is False
    assert res["read_protection"]["active"] is True
    assert res["read_protection"]["ends_at"] == (START + timedelta(seconds=104)).isoformat()
    assert res["action"]["status"] == "AVAILABLE"
    # Read protection never extends the explicit action deadline.
    w.set_now(START + timedelta(seconds=96))
    res = lc.evaluate_variant_lifecycle(
        counter,
        observer="user:alice",
        now=w.now,
        action_deadline=START + timedelta(seconds=95),
    )
    assert res["read_protection"]["active"] is True
    assert res["action"]["status"] == "EXPIRED"
    assert res["natural"]["window_end"] == (START + timedelta(seconds=180)).isoformat()
    # The correction does not reset the root material date or the natural window.
    assert res["raw_date"] == START.isoformat()


def test_old_news_repromotion_keeps_raw_date_and_does_not_extend_window(history_env):
    w = history_env
    w.set_now(START)
    card, root = w.emit_card("user:carol", "上期披露：某人仍为第一大股东", symbols=("AAA",))
    # First exposure only to bob (not public, not alice).
    w.deliver(root, "user:bob")
    w.set_now(START + timedelta(seconds=200))
    # Re-promoted to alice for the first time at t+200: old news, not a fresh flash.
    w.receipt_deliver(root, "user:alice", plan_id="repromote")
    res = lc.evaluate_variant_lifecycle(root, observer="user:alice", now=w.now)
    assert res["raw_date"] == START.isoformat()
    assert res["first_received_at"] == (START + timedelta(seconds=200)).isoformat()
    assert res["flash"]["active"] is False
    assert res["natural"]["active"] is False
    assert res["old_news"] is True
    assert res["action"]["status"] == "AVAILABLE"  # humans can still trade
    assert res["missed_reasons"] == ["arrived_after_natural_window"]

    # Bob already knew it; a duplicate re-delivery at t+210 is not a first receipt.
    w.set_now(START + timedelta(seconds=210))
    w.deliver(root, "user:bob", reason="REPEAT_EXPOSURE")
    res_bob = lc.evaluate_variant_lifecycle(root, observer="user:bob", now=w.now)
    assert res_bob["first_received_at"] == START.isoformat()
    assert res_bob["old_news"] is False
    assert res_bob["is_old"] is True


def test_action_and_business_deadlines_are_independent(history_env):
    w = history_env
    w.set_now(START)
    _card, v = w.emit_card("user:bob", "某公司公告", symbols=("AAA",))
    w.deliver(v, "user:alice")

    # Effective at t+10, reaction delay 5 -> actionable at t+15.
    base = dict(
        observer="user:alice",
        delivered_at=START.isoformat(),
        effective_at=(START + timedelta(seconds=10)).isoformat(),
        reaction_delay_seconds=5,
    )
    w.set_now(START + timedelta(seconds=14))
    res = lc.evaluate_variant_lifecycle(v, now=w.now, action_deadline=START + timedelta(seconds=20), **base)
    assert res["action"]["available_at"] == (START + timedelta(seconds=15)).isoformat()
    assert res["action"]["status"] == "WAITING"

    w.set_now(START + timedelta(seconds=16))
    res = lc.evaluate_variant_lifecycle(v, now=w.now, action_deadline=START + timedelta(seconds=20), **base)
    assert res["action"]["status"] == "AVAILABLE"
    assert res["action"]["remaining_seconds"] == 4.0

    # Deadline earlier than the actionable instant -> missed, never available.
    w.set_now(START + timedelta(seconds=11))
    res = lc.evaluate_variant_lifecycle(v, now=w.now, action_deadline=START + timedelta(seconds=12), **base)
    assert res["action"]["status"] == "MISSED"
    assert res["action"]["missed_reason"] == "deadline_before_available"
    assert "deadline_before_available" in res["missed_reasons"]

    # Business obligation keeps its own clock; news ageing does not end it.
    w.set_now(START + timedelta(seconds=400))
    res = lc.evaluate_variant_lifecycle(
        v, now=w.now, business_deadline=START + timedelta(seconds=900), **base
    )
    assert res["archived"] is True
    assert res["business"]["status"] == "OPEN"
    assert res["business"]["independent_of_news"] is True
    assert "action_deadline_passed" not in res["missed_reasons"]  # no deadline supplied here
    # Suspended bank state explicitly supplied stays valid after news expiry.
    res2 = lc.evaluate_variant_lifecycle(
        v, now=w.now, business_state="suspended", business_deadline=START + timedelta(seconds=900), **base
    )
    assert res2["business"]["status"] == "suspended"
    # Deadline reached -> business due/expired on its own clock.
    w.set_now(START + timedelta(seconds=901))
    res3 = lc.evaluate_variant_lifecycle(
        v, now=w.now, business_deadline=START + timedelta(seconds=900), **base
    )
    assert res3["business"]["status"] == "EXPIRED"


def test_private_or_unpublished_material_has_no_expiry_oracle(history_env):
    w = history_env
    w.set_now(START)
    _card, private = w.emit_card("user:alice", "尚未发出的私密稿", symbols=("AAA",))
    # Not delivered to bob and never broadcast publicly.
    w.set_now(START + timedelta(seconds=500))
    assert lc.evaluate_variant_lifecycle(private, observer="user:bob", now=w.now) is None
    assert lc.evaluate_variant_lifecycle(private, observer=None, now=w.now) is None
    # The author may read her own material; existence/expiry is not an oracle.
    own = lc.evaluate_variant_lifecycle(private, observer="user:alice", now=w.now)
    assert own is not None
    assert own["archived"] is True

    # A future broadcast does not exist yet: before the broadcast time the public
    # lifecycle is still unknown, at/after it becomes readable.
    w.advance(10)
    _card2, public = w.emit_card("user:alice", "公开广播稿", symbols=("AAA",))
    w.broadcast(public, at=w.now)
    # Public mode at a time before broadcast (simulate with an earlier now).
    assert lc.evaluate_variant_lifecycle(public, now=START + timedelta(seconds=1)) is None
    assert lc.evaluate_variant_lifecycle(public, now=w.now) is not None
    assert lc.evaluate_variant_lifecycle(public, now=w.now)["first_public_at"] == w.now.isoformat()


def test_lifecycle_reads_do_not_mutate_any_record(history_env):
    w = history_env
    w.set_now(START)
    card, root = w.emit_card("user:bob", "只读测试稿", symbols=("AAA",))
    w.deliver(root, "user:alice")
    w.deliver(root, "user:bob")
    w.broadcast(root, at=w.now)
    w.record_fact("world:ro:fact", occurred_at=w.now, scope=("AAA",))
    w.publish_fact("world:ro:fact", summary="只读事实公开")
    w.set_now(START + timedelta(seconds=400))
    before = _counts()
    snapshot = get_connection().execute(
        "SELECT event_id, event_type, occurred_at FROM events ORDER BY event_id"
    ).fetchall()
    for observer in (None, "user:alice", "user:bob", "user:carol"):
        lc.evaluate_variant_lifecycle(root, observer=observer, now=w.now)
        lc.evaluate_fact_lifecycle("world:ro:fact", now=w.now)
    lc.classify_public_facts(now=w.now)
    lc.is_natural_forward_allowed(root, now=w.now)
    after = _counts()
    assert before == after
    snapshot2 = get_connection().execute(
        "SELECT event_id, event_type, occurred_at FROM events ORDER BY event_id"
    ).fetchall()
    assert [tuple(r) for r in snapshot] == [tuple(r) for r in snapshot2]
    card_row = news_db.get_main_card(card)
    assert card_row is not None and card_row.is_suppressed is False


def test_fact_ended_normally_is_not_a_retracted_report(history_env):
    w = history_env
    w.set_now(START)
    suspend = "world:bank:harbor:redemption-suspended"
    resume = "world:bank:harbor:redemption-resumed"
    w.record_fact(suspend, subject="bank:harbor", occurred_at=w.now, scope=("AAA", "bank:harbor"))
    w.publish_fact(suspend, at=START + timedelta(seconds=10), summary="港区银行暂停兑付")
    w.advance(20)
    w.record_fact(
        resume,
        subject="bank:harbor",
        occurred_at=w.now,
        scope=("AAA", "bank:harbor"),
        attributes={"ends_fact_key": suspend},
    )
    # The resumption has occurred internally but is not public yet: the public
    # view must still show the suspension as active, never "ended".
    assert lc.evaluate_fact_lifecycle(suspend, now=w.now)["state"] == "active"
    assert lc.evaluate_fact_lifecycle(resume, now=w.now) is None

    w.publish_fact(
        resume,
        at=START + timedelta(seconds=50),
        summary="港区银行恢复兑付",
        public_attributes={"ends_fact_key": suspend},
    )
    at = START + timedelta(seconds=60)
    ended = lc.evaluate_fact_lifecycle(suspend, now=at)
    resumed = lc.evaluate_fact_lifecycle(resume, now=at)
    assert ended["state"] == "ended"
    assert ended["ended"] is True and ended["report_error"] is False
    assert ended["ended_by"] == resume
    assert ended["occurred"] is True  # history keeps the fact that did happen
    assert resumed["state"] == "active"
    # At a cutoff before the resumption disclosure, the suspension was active.
    earlier = lc.evaluate_fact_lifecycle(suspend, now=START + timedelta(seconds=20))
    assert earlier["state"] == "active"
    assert earlier["ended_by"] is None


def test_retracted_report_error_is_distinct_from_ended_state(history_env):
    w = history_env
    w.set_now(START)
    false_report = "world:bank:harbor:false-suspension"
    w.record_fact(false_report, subject="bank:harbor", occurred_at=w.now, scope=("AAA", "bank:harbor"))
    w.publish_fact(false_report, at=START + timedelta(seconds=5), summary="传闻港区银行停兑")
    w.advance(30)
    w.retract_fact(
        false_report,
        reason="announcement_was_wrong",
        at=w.now,
        summary="更正：港区银行停兑公告系误报",
    )
    at = w.now + timedelta(seconds=5)
    state = lc.evaluate_fact_lifecycle(false_report, now=at)
    assert state["state"] == "retracted"
    assert state["report_error"] is True
    assert state["ended"] is False
    assert state["ended_by"] is None
    assert state["retracted_at"] is not None
    # Before the retraction public report the fact was still shown as reported.
    before = lc.evaluate_fact_lifecycle(false_report, now=START + timedelta(seconds=10))
    assert before["state"] == "active"
    assert before["report_error"] is False


def test_undisclosed_fact_is_invisible_and_cannot_end_a_public_one(history_env):
    w = history_env
    w.set_now(START)
    public_fact = "world:bank:harbor:redemption-suspended"
    w.record_fact(public_fact, subject="bank:harbor", occurred_at=w.now, scope=("AAA", "bank:harbor"))
    w.publish_fact(public_fact, at=START + timedelta(seconds=5), summary="港区银行暂停兑付")
    w.advance(10)
    hidden = "world:bank:harbor:hidden-resume"
    w.record_fact(
        hidden,
        subject="bank:harbor",
        occurred_at=w.now,
        scope=("AAA", "bank:harbor"),
        attributes={"ends_fact_key": public_fact},
        evidence={"marker": "HIDDEN-INTERNAL-EVIDENCE"},
    )
    at = START + timedelta(seconds=40)
    assert lc.evaluate_fact_lifecycle(hidden, now=at) is None
    public = lc.evaluate_fact_lifecycle(public_fact, now=at)
    assert public["state"] == "active"
    # No public serialisation may mention the hidden fact or its evidence.
    import json

    blob = json.dumps(public, ensure_ascii=False)
    assert hidden not in blob and "HIDDEN-INTERNAL-EVIDENCE" not in blob
    # The event store / facts view must not leak it either.
    assert "hidden-resume" not in json.dumps(lc.classify_public_facts(now=at), ensure_ascii=False)


def test_lifecycle_task_handler_is_exported_read_only_and_never_leaks(history_env):
    w = history_env
    w.set_now(START)
    _card, root = w.emit_card("user:bob", "可公开的时效任务稿", symbols=("AAA",))
    _card2, private = w.emit_card("user:bob", "只给 carol 的私密稿", symbols=("AAA",))
    w.deliver(root, "user:alice")
    w.deliver(private, "user:carol")
    w.set_now(START + timedelta(seconds=30))

    from ifrontier.services import news_time

    # default_handlers merges module-level TIME_TASK_HANDLERS (runner only
    # needed for the reaction kinds; lifecycle itself has no runner dependency).
    handlers = news_time.default_handlers(object())
    assert "NEWS_LIFECYCLE" in handlers
    handler = handlers["NEWS_LIFECYCLE"]
    before = _counts()
    result = handler(
        {
            "task_id": "t-life-1",
            "kind": "NEWS_LIFECYCLE",
            "payload": {
                "variant_id": root,
                "observer": "user:alice",
                "reaction_delay_seconds": 40,
                "action_deadline": (START + timedelta(seconds=80)).isoformat(),
            },
        },
        w.now,
    )
    assert result["status"] == "DONE" and result["read_only"] is True
    assert result["variant_id"] == root and result["observer"] == "user:alice"
    assert result["natural_active"] is True
    assert result["action"]["status"] == "WAITING"
    assert result["action"]["available_at"] == (START + timedelta(seconds=40)).isoformat()
    assert _counts() == before  # pure read: no row deleted/written
    # A variant the observer never received is indistinguishable from missing;
    # the handler never leaks its title/existence.
    hidden = handler(
        {"task_id": "t-life-2", "kind": "NEWS_LIFECYCLE", "payload": {"variant_id": private, "observer": "user:alice"}},
        w.now,
    )
    assert hidden["status"] == "DONE" and hidden["reason"] == "NOT_VISIBLE_OR_NOT_FOUND"
    assert "私密稿" not in json.dumps(hidden, ensure_ascii=False)
    # Public-only mode can still classify a broadcast version.
    w.broadcast(root, at=w.now)
    public = handler(
        {"task_id": "t-life-3", "kind": "NEWS_LIFECYCLE", "payload": {"variant_id": root, "observer": "public"}},
        w.now,
    )
    assert public["status"] == "DONE" and public["observer"] is None
    assert public["natural_active"] is True
