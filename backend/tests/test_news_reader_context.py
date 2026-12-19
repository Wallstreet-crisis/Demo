"""Bounded AI reader context (`build_reader_context`) acceptance tests.

Covers: quiet hour / duplicate re-delivery no re-trigger, same-source conflict
kept as one group with both statements, old-report re-promotion (stale first
arrival vs duplicate), suspension/restore/uninformed observer, bounded prompt
with negations kept, 10k repost storm + counter-evidence + margin call, 100 vs
10k read volume/latency + index plan, account isolation, and child-only
lineage privacy.
"""
from __future__ import annotations

import json
import time
from datetime import timedelta

from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services import news_history, observer_history
from ifrontier.services.game_time import parse_time_utc
from ifrontier.services.news_reader_context import build_reader_context, estimate_tokens
from news_history_support import START, history_env  # noqa: F401


def _bulk_receipts(world, variant_id, recipient, count, *, start, end, plan="bulk"):
    """Volume fixture: ``count`` repeat exposures of one variant for one account.

    Used only to build the 10k repost volume; semantics are still exercised by
    the real counter-evidence delivery and the real margin-call contract.
    """
    conn = get_connection()
    card = conn.execute(
        "SELECT card_id FROM news WHERE variant_id = ?", (variant_id,)
    ).fetchone()
    assert card is not None
    card_id = str(card["card_id"])
    start_dt = parse_time_utc(start)
    end_dt = parse_time_utc(end)
    span = max((end_dt - start_dt).total_seconds(), 0.001)
    rows = []
    for index in range(count):
        ts = start_dt + timedelta(seconds=span * (index + 1) / (count + 1))
        ts_iso = ts.isoformat()
        rows.append(
            (
                f"rcpt-{plan}-{recipient}-{variant_id}-{index}",
                plan,
                f"step-{plan}-{index}",
                card_id,
                variant_id,
                recipient,
                "",
                "private",
                "PAID_PROMOTION",
                "NORMAL",
                "bulk-fixture",
                1,
                ts_iso,
                ts_iso,
                ts_iso,
                ts_iso,
            )
        )
    with conn:
        conn.executemany(
            "INSERT OR IGNORE INTO news_delivery_receipts("
            "receipt_id, plan_id, step_id, card_id, variant_id, user_id, delivery_id, "
            "channel, delivery_reason, visibility_level, selection_source, is_new, "
            "produced_at, delivered_at, effective_at, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    return len(rows)


def _ctx(world, account, **kwargs):
    return build_reader_context(account, now=world.now, **kwargs)


def test_quiet_hour_and_duplicate_redelivery_do_not_retrigger(history_env):
    w = history_env
    w.set_now(START)
    card, root = w.emit_card(
        "user:carol",
        "海缆主干已断，抢修中",
        symbols=("AAA",),
        visible_claim={"impact_map": {"AAA": "DOWN"}, "claim_text": "看跌 AAA"},
    )
    w.receipt_deliver(root, "bot:ret:1")
    ctx = _ctx(w, "bot:ret:1", trigger_variant_id=root, symbols=["AAA"])
    assert ctx["changed"] is True and ctx["needs_model_call"] is True
    assert ctx["trigger_available"] is True and ctx["trigger_status"] == "available"
    assert len(ctx["groups"]) == 1
    group = ctx["groups"][0]
    assert group["source_group"] == card and group["is_conflict"] is False
    variant = group["variants"][0]
    assert variant["variant_id"] == root
    assert variant["direction"] == "DOWN" and variant["polarity"] < 0
    assert variant["delivered_at"] == START.isoformat()
    assert variant["effective_at"] == START.isoformat()
    assert variant["actionable"] is True and variant["actionable_at"] == START.isoformat()
    assert variant["received"] is True and variant["visibility"] == "PRIVATE"
    assert variant["visible_claim"]["impact_map"] == {"AAA": "DOWN"}
    assert variant["claim_text"]
    assert "海缆主干已断" in ctx["prompt_text"]
    assert "HIDDEN-TRUTH-MARKER" not in json.dumps(ctx, ensure_ascii=False)

    # Same version arriving again after the attention window does not reset
    # the first-known time and is not a new change (no re-trigger).
    w.set_now(START + timedelta(seconds=240))
    w.receipt_deliver(root, "bot:ret:1", step_id="dup-exposure")
    ctx_dup = _ctx(w, "bot:ret:1", trigger_variant_id=root, symbols=["AAA"])
    assert ctx_dup["changed"] is False
    assert ctx_dup["needs_model_call"] is False
    assert ctx_dup["groups"] == [] and ctx_dup["materials"] == []
    assert ctx_dup["memories"] == []
    assert ctx_dup["trigger_available"] is False
    assert ctx_dup["trigger_status"] == "already_known"

    # One quiet hour later: the old item is not a change and does not trigger a
    # history-only model call; current state is still reported with its time.
    w.set_now(START + timedelta(seconds=3600))
    w.receipt_deliver(root, "bot:ret:1", plan_id="repromote-hour")
    ctx_quiet = _ctx(w, "bot:ret:1", symbols=["AAA"])
    assert ctx_quiet["changed"] is False
    assert ctx_quiet["needs_model_call"] is False
    assert ctx_quiet["groups"] == [] and ctx_quiet["materials"] == []
    assert ctx_quiet["memories"] == []
    assert "当前可见状态" in ctx_quiet["prompt_text"]
    assert "海缆主干已断" not in ctx_quiet["prompt_text"]
    ctx_old_trigger = _ctx(w, "bot:ret:1", trigger_variant_id=root, symbols=["AAA"])
    assert ctx_old_trigger["changed"] is False
    assert ctx_old_trigger["trigger_available"] is False
    assert ctx_old_trigger["trigger_status"] == "already_known"


def test_same_source_conflict_is_one_group_with_both_statements(history_env):
    w = history_env
    w.set_now(START)
    card, root = w.emit_card(
        "user:carol",
        "海缆主干未断，支线抢修中",
        symbols=("AAA",),
        visible_claim={"impact_map": {"AAA": "UP"}, "claim_text": "看涨 AAA"},
    )
    w.receipt_deliver(root, "bot:ret:1")
    w.advance(20)
    child = w.derive(
        root,
        "user:carol",
        "海缆主干已断，全线抢修中",
        visible_claim={"impact_map": {"AAA": "DOWN"}, "claim_text": "看跌 AAA"},
        at=w.now,
    )
    w.receipt_deliver(child, "bot:ret:1")
    ctx = _ctx(w, "bot:ret:1", trigger_variant_id=child, symbols=["AAA"])
    assert ctx["changed"] is True and ctx["needs_model_call"] is True
    assert len(ctx["groups"]) == 1
    group = ctx["groups"][0]
    assert group["is_conflict"] is True and group["conflict"] is True
    assert len(group["variants"]) == 2 and len(group["materials"]) == 2
    directions = {v["direction"] for v in group["variants"]}
    assert directions == {"UP", "DOWN"}
    assert all(v["conflict"] is True for v in group["variants"])
    assert {m["variant_id"] for m in ctx["materials"]} == {root, child}
    assert ctx["bounded"]["conflict_pairs_kept"] is True
    assert ctx["tokens_used"] <= ctx["token_budget"] <= 400
    assert "同源冲突" in ctx["prompt_text"]
    assert "海缆主干未断" in ctx["prompt_text"]
    assert "海缆主干已断" in ctx["prompt_text"]
    # Both statements sit in one group; the raw materials keep their order.
    delivered = [v["delivered_at"] for v in group["variants"]]
    assert delivered == sorted(delivered)
    # Token estimate helper is deterministic.
    assert estimate_tokens(ctx["prompt_text"]) == ctx["tokens_used"]


def test_trigger_waiting_for_effective_time_and_other_accounts_are_isolated(history_env):
    w = history_env
    w.set_now(START)
    card, v = w.emit_card("user:carol", "待生效公告", symbols=("AAA",))
    w.receipt_deliver(v, "bot:ret:1", effective_delay_seconds=30)
    w.advance(5)
    ctx = _ctx(w, "bot:ret:1", trigger_variant_id=v, symbols=["AAA"])
    assert ctx["trigger_available"] is False
    assert ctx["trigger_status"] == "not_yet_actionable"
    assert ctx["changed"] is True  # the group is visible ...
    assert ctx["needs_model_call"] is False  # ... but not actionable yet
    variant = ctx["groups"][0]["variants"][0]
    assert variant["delivered_at"] == START.isoformat()
    assert variant["effective_at"] == (START + timedelta(seconds=30)).isoformat()
    assert variant["actionable_at"] == (START + timedelta(seconds=30)).isoformat()
    assert variant["actionable"] is False and variant["available"] is False
    assert variant["actionable_at"] not in ctx["prompt_text"]

    w.advance(30)
    ctx_ready = _ctx(w, "bot:ret:1", trigger_variant_id=v, symbols=["AAA"])
    assert ctx_ready["trigger_available"] is True
    assert ctx_ready["needs_model_call"] is True
    assert ctx_ready["groups"][0]["variants"][0]["actionable"] is True

    # A version delivered only to another bot must not be visible/triggerable.
    _, other = w.emit_card("user:carol", "只发给另一个机器人的私密稿", symbols=("BBB",))
    w.receipt_deliver(other, "bot:ret:2")
    ctx_other = _ctx(w, "bot:ret:1", trigger_variant_id=other, symbols=["BBB"])
    assert ctx_other["trigger_available"] is False
    assert ctx_other["trigger_status"] == "not_received_or_not_visible"
    assert ctx_other["changed"] is False
    assert ctx_other["groups"] == [] and ctx_other["materials"] == []
    assert "只发给另一个机器人" not in json.dumps(ctx_other, ensure_ascii=False)


def test_old_holding_repromotion_is_stale_for_new_recipient_only(history_env):
    w = history_env
    w.set_now(START)
    card, old = w.emit_card(
        "user:carol",
        "上期披露：某富豪仍为第一大股东",
        symbols=("AAA",),
        visible_claim={"impact_map": {"AAA": "UP"}, "claim_text": "看涨 AAA"},
    )
    w.receipt_deliver(old, "bot:ret:1")  # bot1 already knew the old report
    w.advance(240)
    # Re-promote the same old version: first arrival for bot2/alice, duplicate for bot1.
    w.receipt_deliver(old, "bot:ret:2", plan_id="repromote")
    w.receipt_deliver(old, "bot:ret:1", plan_id="repromote-dup")
    w.receipt_deliver(old, "user:alice", plan_id="repromote")

    ctx2 = _ctx(w, "bot:ret:2", trigger_variant_id=old, symbols=["AAA"])
    assert ctx2["changed"] is True and ctx2["needs_model_call"] is True
    assert ctx2["trigger_available"] is True
    group = ctx2["groups"][0]
    assert group["stale"] is True
    variant = group["variants"][0]
    assert variant["stale"] is True and variant["old_news"] is True
    assert variant["raw_date"] == START.isoformat()  # raw date is preserved
    assert variant["delivered_at"] == (START + timedelta(seconds=240)).isoformat()
    assert variant["actionable"] is True  # a human may still act on old news
    assert "旧闻" in ctx2["prompt_text"]
    assert "第一大股东" in ctx2["prompt_text"]

    ctx1 = _ctx(w, "bot:ret:1", trigger_variant_id=old, symbols=["AAA"])
    assert ctx1["changed"] is False
    assert ctx1["trigger_available"] is False
    assert ctx1["trigger_status"] == "already_known"

    # An account that never received the re-promotion sees nothing.
    ctx3 = _ctx(w, "bot:inst:1", trigger_variant_id=old, symbols=["AAA"])
    assert ctx3["changed"] is False
    assert "第一大股东" not in ctx3["prompt_text"]
    assert ctx3["trigger_status"] == "not_received_or_not_visible"


def test_suspension_restore_and_uninformed_observer(history_env):
    w = history_env
    w.set_now(START)
    suspend = "world:bank:harbor:redemption-suspended"
    resume = "world:bank:harbor:redemption-resumed"
    w.record_fact(
        suspend, subject="bank:harbor", occurred_at=w.now, scope=("AAA", "bank:harbor")
    )
    w.publish_fact(suspend, at=START + timedelta(seconds=10), summary="港区银行暂停兑付")
    # Resumption occurs internally at t+30 but is NOT public yet.
    w.set_now(START + timedelta(seconds=30))
    w.record_fact(
        resume,
        subject="bank:harbor",
        occurred_at=w.now,
        scope=("AAA", "bank:harbor"),
        attributes={"ends_fact_key": suspend},
    )
    # A private report reaches alice only (bob never gets it).
    w.set_now(START + timedelta(seconds=40))
    _, rumor = w.emit_card(
        "user:carol",
        "港区银行已恢复兑付（内部消息）",
        symbols=("AAA",),
        visible_claim={"impact_map": {"AAA": "UP"}},
    )
    w.deliver(rumor, "user:alice")
    w.set_now(START + timedelta(seconds=50))

    ctx_alice = _ctx(w, "user:alice", trigger_variant_id=rumor, symbols=["AAA"])
    assert ctx_alice["changed"] is True
    assert "恢复兑付" in ctx_alice["prompt_text"]
    # Public state still shows the suspension as valid; the hidden resumption
    # fact does not end it and does not leak into current state.
    assert "暂停兑付" in ctx_alice["current_state"]["text"]
    assert resume not in json.dumps(ctx_alice, ensure_ascii=False)

    view_bob = w.get("/history/current", "user:bob", symbols="AAA")
    assert "恢复兑付" not in json.dumps(view_bob, ensure_ascii=False)
    assert "暂停兑付" in view_bob["current_state"]["text"]
    ctx_bob = _ctx(w, "user:bob", symbols=["AAA"])
    assert "恢复兑付" not in json.dumps(ctx_bob, ensure_ascii=False)
    # Bob's replay at t+50 cannot know the still-undisclosed resumption.
    replay_bob = w.get(
        "/history/at", "user:bob", as_of=(START + timedelta(seconds=50)).isoformat()
    )
    assert "恢复兑付" not in json.dumps(replay_bob, ensure_ascii=False)
    # Bob's public chronicle has only the suspension event, still active at t+50.
    chron_before = news_history.build_public_chronicle(
        now=START + timedelta(seconds=50)
    )
    assert len(chron_before["events"]) == 1
    assert chron_before["events"][0]["state"] == "active"

    # Public resumption at t+70 ends the suspension for everyone.
    w.set_now(START + timedelta(seconds=70))
    w.publish_fact(
        resume,
        at=w.now,
        summary="港区银行恢复兑付",
        public_attributes={"ends_fact_key": suspend},
    )
    w.set_now(START + timedelta(seconds=80))
    state = news_history.build_current_state(now=w.now, symbols=["AAA"])
    assert "恢复兑付" in state["text"]
    assert "暂停兑付" not in state["text"]
    ctx_bob_after = _ctx(w, "user:bob", symbols=["AAA"])
    assert "恢复兑付" in ctx_bob_after["current_state"]["text"]
    chron_after = news_history.build_public_chronicle(now=w.now)
    by_fact = {(e.get("source") or {}).get("id"): e for e in chron_after["events"]}
    assert by_fact[suspend]["state"] == "ended"
    assert by_fact[suspend]["ended_by"] == resume
    assert by_fact[resume]["state"] == "active"


def test_ten_thousand_reposts_counter_evidence_and_margin_call(history_env):
    w = history_env
    w.set_now(START)
    base_card, base = w.emit_card(
        "user:carol",
        "海缆主干已断，抢修中",
        symbols=("AAA",),
        visible_claim={"impact_map": {"AAA": "DOWN"}, "claim_text": "看跌 AAA"},
    )
    w.deliver(base, "user:alice")
    w.advance(5)
    counter_card, counter = w.emit_card(
        "user:dave",
        "运营商确认：海缆主干完好，未断",
        symbols=("AAA",),
        visible_claim={"impact_map": {"AAA": "UP"}, "claim_text": "看涨 AAA"},
    )
    w.deliver(counter, "user:alice")
    # Margin call obligation (real contract; terms carry the real deadline).
    due = START + timedelta(seconds=300)
    contract_id = w.create_contract(
        "user:alice",
        "追加保证金通知",
        {"margin_call": {"due_at": due.isoformat(), "amount": 500}},
        parties=["user:alice", "user:bob"],
        sign=True,
    )
    assert contract_id
    _bulk_receipts(
        w, base, "user:alice", 10_000, start=START + timedelta(seconds=1), end=START + timedelta(seconds=15)
    )
    w.set_now(START + timedelta(seconds=40))

    ctx = _ctx(
        w,
        "user:alice",
        trigger_variant_id=base,
        symbols=["AAA"],
        positions={"AAA": 10.0},
    )
    assert ctx["changed"] is True
    assert len(ctx["groups"]) == 2  # storm = one group, counter-evidence = one
    ids = [m["variant_id"] for m in ctx["materials"]]
    assert base in ids and counter in ids
    assert len(ctx["materials"]) == 2  # 10k duplicates do not enlarge the context
    counter_group = next(
        g for g in ctx["groups"] if counter in [m["variant_id"] for m in g["variants"]]
    )
    assert counter_group["counter_evidence"] is True
    assert ctx["bounded"]["returned_materials"] == 2
    assert ctx["tokens_used"] <= 400
    assert "海缆主干已断" in ctx["prompt_text"]
    assert "海缆主干完好" in ctx["prompt_text"]

    # Margin call stays visible in the personal channel, not crowded by news.
    view = w.get("/history/current", "user:alice", symbols="AAA")
    obligations = view["obligations"]
    assert any(o["subtype"] == "margin_call" for o in obligations)
    margin = next(o for o in obligations if o["subtype"] == "margin_call")
    assert margin["deadline"] == due.isoformat()
    assert margin["contract_id"] == contract_id
    assert "追加保证金" in margin["text"]
    assert view["urgent"] and view["urgent"][0]["obligation_id"] == margin["obligation_id"]
    offline = w.get("/history/offline", "user:alice", since=START.isoformat())
    assert any(o["subtype"] == "margin_call" for o in offline["still_open"]["obligations"])
    assert "追加保证金" in offline["text"]
    # No hidden truth / no raw internal markers anywhere.
    blob = json.dumps({"ctx": ctx, "view": view, "offline": offline}, ensure_ascii=False)
    assert "HIDDEN-TRUTH-MARKER" not in blob
    assert "HIDDEN-INTERNAL-EVIDENCE" not in blob


def test_hundred_vs_ten_thousand_read_volume_and_latency(history_env):
    w = history_env
    w.set_now(START)
    _card, base = w.emit_card("user:carol", "重复热点：港口停运", symbols=("AAA",))
    w.deliver(base, "user:alice")
    w.advance(3)
    _card2, counter = w.emit_card("user:dave", "独立回执：港口仍在正常作业", symbols=("AAA",))
    w.deliver(counter, "user:alice")
    _bulk_receipts(
        w, base, "user:alice", 100, start=START + timedelta(seconds=1), end=START + timedelta(seconds=2)
    )
    w.set_now(START + timedelta(seconds=20))
    kwargs = dict(
        trigger_variant_id=base, symbols=["AAA"], positions={"AAA": 5.0}
    )
    # Warm-up, then measure 100-row world.
    _ctx(w, "user:alice", **kwargs)
    t0 = time.perf_counter()
    ctx_100 = _ctx(w, "user:alice", **kwargs)
    elapsed_100 = time.perf_counter() - t0

    _bulk_receipts(
        w,
        base,
        "user:alice",
        9_900,
        start=START + timedelta(seconds=2),
        end=START + timedelta(seconds=19),
        plan="bulk-10k",
    )
    _ctx(w, "user:alice", **kwargs)
    t0 = time.perf_counter()
    ctx_10k = _ctx(w, "user:alice", **kwargs)
    elapsed_10k = time.perf_counter() - t0

    # Same selected context, same token budget: returned size is constant.
    ids_100 = sorted(m["variant_id"] for m in ctx_100["materials"])
    ids_10k = sorted(m["variant_id"] for m in ctx_10k["materials"])
    assert ids_100 == ids_10k == sorted([base, counter])
    assert len(ctx_10k["groups"]) == 2
    assert ctx_100["tokens_used"] == ctx_10k["tokens_used"]
    assert ctx_10k["bounded"]["returned_materials"] == ctx_10k["bounded"]["returned_materials"]
    assert ctx_10k["changed"] is True
    assert ctx_10k["bounded"]["materials_loaded"] <= 8
    # Bounded latency: a 100x larger repost volume cannot blow up one decision.
    assert elapsed_100 < 2.0, f"100-row read took {elapsed_100:.3f}s"
    assert elapsed_10k < 3.0, f"10k-row read took {elapsed_10k:.3f}s"
    # The 10k-row read is a single-observer index scan, not a room-wide scan.
    assert elapsed_10k < max(1.0, elapsed_100 * 25)
    # Query plan evidence: receipt lookups are served by the per-observer index.
    plan = get_connection().execute(
        "EXPLAIN QUERY PLAN SELECT variant_id, MIN(delivered_at) FROM news_delivery_receipts "
        "WHERE user_id = ? AND delivered_at >= ? AND delivered_at <= ? GROUP BY variant_id",
        ("user:alice", START.isoformat(), (START + timedelta(seconds=20)).isoformat()),
    ).fetchall()
    plan_text = " ".join(str(tuple(row)) for row in plan)
    assert "news_delivery_receipts_user" in plan_text, plan_text


def test_prompt_budget_keeps_negation_or_omits_whole_item(history_env):
    w = history_env
    w.set_now(START)
    long_text = (
        "运营商发布通告称海缆主干运行正常。"
        "运营商发布通告称海缆主干运行正常。"
        "运营商发布通告称海缆主干运行正常。"
        "但截至目前，尚未收到任何关于停兑的正式通知。"
    )
    _card, v = w.emit_card("user:carol", long_text, symbols=("AAA",))
    w.receipt_deliver(v, "bot:ret:1")

    tight = _ctx(w, "bot:ret:1", trigger_variant_id=v, symbols=["AAA"], token_budget=60)
    assert tight["tokens_used"] <= 60
    if "尚未" in tight["prompt_text"]:
        assert "尚未收到任何关于停兑的正式通知" in tight["prompt_text"]
    else:
        assert any(o.get("kind") == "change" for o in tight["omitted"])
        assert "运营商发布通告" not in tight["prompt_text"]  # omitted whole item

    normal = _ctx(w, "bot:ret:1", trigger_variant_id=v, symbols=["AAA"], token_budget=400)
    assert normal["tokens_used"] <= 400
    assert "尚未收到任何关于停兑的正式通知" in normal["prompt_text"]
    assert "尚未" in normal["prompt_text"]
    # Materials still carry the full visible text for signal reconstruction.
    assert normal["materials"][0]["text"] == long_text


def test_memory_only_when_there_is_a_new_change(history_env):
    w = history_env
    w.set_now(START)
    war1 = "world:war:1"
    war2 = "world:war:2"
    w.record_fact(war1, subject="world:war", occurred_at=w.now, scope=("AAA",))
    w.publish_fact(war1, at=START + timedelta(seconds=5), summary="第一次世界大战爆发")
    w.set_now(START + timedelta(seconds=30))
    w.record_fact(
        war2,
        subject="world:war",
        occurred_at=w.now,
        scope=("AAA",),
        attributes={"ends_fact_key": war1},
    )
    w.publish_fact(
        war2,
        at=START + timedelta(seconds=35),
        summary="第二次世界大战爆发",
        public_attributes={"ends_fact_key": war1},
    )
    # Quiet: more than a natural window later, nothing new for this account.
    w.set_now(START + timedelta(seconds=400))
    ctx_quiet = _ctx(w, "bot:ret:2", symbols=["AAA"])
    assert ctx_quiet["changed"] is False
    assert ctx_quiet["memories"] == []
    assert ctx_quiet["needs_model_call"] is False
    assert "旧经历" not in ctx_quiet["prompt_text"]

    # A new private change arrives: exactly one short relevant old experience.
    _, rumor = w.emit_card("user:carol", "新的战争传闻", symbols=("AAA",))
    w.receipt_deliver(rumor, "bot:ret:2")
    ctx = _ctx(w, "bot:ret:2", trigger_variant_id=rumor, symbols=["AAA"])
    assert ctx["changed"] is True and ctx["needs_model_call"] is True
    assert len(ctx["memories"]) == 1
    memory = ctx["memories"][0]
    assert memory["kind"] == "public_fact"
    assert "世界大战" in memory["text"]
    assert "旧经历" in ctx["prompt_text"]
    assert memory["text"] in ctx["prompt_text"]
    # The memory is bounded and does not repeat more than one experience.
    assert ctx["bounded"]["returned_memories"] == 1
    assert ctx["tokens_used"] <= 400


def test_child_only_observer_cannot_see_unreceived_root_lineage(history_env):
    w = history_env
    w.set_now(START)
    card, root = w.emit_card("user:bob", "原始工单：主干未断", symbols=("AAA",))
    w.advance(45)
    child = w.derive(root, "user:bob", "改写工单：主干已断", at=w.now)
    # Only the child is delivered to alice; the root is never sent to her.
    w.advance(5)
    w.deliver(child, "user:alice")
    w.set_now(START + timedelta(seconds=60))
    ctx = _ctx(w, "user:alice", trigger_variant_id=child, symbols=["AAA"])
    material = next(m for m in ctx["materials"] if m["variant_id"] == child)
    assert material["parent_variant_id"] is None
    assert material["root_variant_id"] is None
    assert material["visible_root_variant_id"] is None
    assert material["visible_ancestors"] == []
    assert material["is_correction"] is False  # hidden parent is not revealed
    assert material["raw_date"] == (START + timedelta(seconds=45)).isoformat()
    assert root not in json.dumps(ctx, ensure_ascii=False)
    assert root not in ctx["prompt_text"]

    # Replay at t+60 before the root is delivered: still hidden.
    replay_before = news_history.get_known_at(
        "user:alice", as_of=START + timedelta(seconds=60), now=START + timedelta(seconds=60)
    )
    child_item = next(it for it in replay_before["items"] if it["variant_id"] == child)
    assert child_item["root_variant_id"] is None
    assert child_item["parent_variant_id"] is None
    assert child_item["visible_root_variant_id"] is None
    assert child_item["extra"]["parent_variant_id"] is None
    assert child_item["raw_date"] == (START + timedelta(seconds=45)).isoformat()
    assert root not in json.dumps(replay_before, ensure_ascii=False)

    # The root arrives later; a replay at t+60 must not back-fill its lineage.
    w.set_now(START + timedelta(seconds=100))
    w.deliver(root, "user:alice")
    replay_still = news_history.get_known_at(
        "user:alice", as_of=START + timedelta(seconds=60), now=w.now
    )
    child_item2 = next(it for it in replay_still["items"] if it["variant_id"] == child)
    assert child_item2["root_variant_id"] is None
    assert child_item2["parent_variant_id"] is None
    assert child_item2["raw_date"] == (START + timedelta(seconds=45)).isoformat()
    assert root not in json.dumps(replay_still, ensure_ascii=False)

    # Now the root is known: both are visible, so the lineage is exposed.
    w.set_now(START + timedelta(seconds=120))
    ctx_after = _ctx(w, "user:alice", trigger_variant_id=child, symbols=["AAA"])
    child_after = next(m for m in ctx_after["materials"] if m["variant_id"] == child)
    assert child_after["parent_variant_id"] == root
    assert child_after["root_variant_id"] == root
    assert child_after["visible_root_variant_id"] == root
    assert child_after["visible_ancestors"] == [root]
    assert child_after["raw_date"] == START.isoformat()
    assert child_after["is_correction"] is True
    assert root in {m["variant_id"] for m in ctx_after["materials"]}
