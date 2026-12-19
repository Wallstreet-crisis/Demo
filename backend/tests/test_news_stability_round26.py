"""Design 28 / M6: bounded attention stability, pause, restart and room isolation."""
from __future__ import annotations

import random

import pytest

from news_time_legacy import assert_timing_mode
from news_time_support import t, timed_news_room


def _forward(h, variant, targets, key):
    return h.env.request(
        "POST",
        "/news/forward",
        room=h.room,
        actor="user:alice",
        headers={"Idempotency-Key": key},
        json={"variant_id": variant, "to_player_ids": list(targets), "request_key": key},
    ).json()


def test_pause_freezes_attention_cycle_and_does_not_read_or_trade(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    random.seed(20261219)
    h = timed_news_room(
        "stability-pause",
        players={"alice": 100_000.0, "host": 100_000.0},
        clock=t(0),
    )
    _card, variant = h.create_material(
        actor="alice", at=t(0), symbol="BLUEGOLD", text="BREAKING: BLUEGOLD 兑付暂停。", direction="DOWN"
    )
    _forward(h, variant, ["bot:ret:1"], "stable-pause-1")
    h.set_clock(t(6))
    h.tick_at(t(6), limit=200)
    assert h.tasks(kind="NEWS_ATTENTION_CYCLE")
    h.pause()
    h.set_clock(t(20))
    h.tick_at(t(20), limit=200)
    assert all(x["status"] == "PENDING" for x in h.tasks(kind="NEWS_ATTENTION_CYCLE"))
    assert h.reaction_tasks() == []
    receipt = h.query(
        "SELECT first_read_at, first_judged_at FROM news_receipt_ledger WHERE user_id='bot:ret:1' AND variant_id=?",
        (variant,),
    )[0]
    assert receipt["first_read_at"] is None and receipt["first_judged_at"] is None
    h.resume()
    h.set_clock(t(20))
    h.tick_at(t(20), limit=200)
    assert all(x["status"] == "DONE" for x in h.tasks(kind="NEWS_ATTENTION_CYCLE"))
    assert len(h.reaction_tasks()) == 1


def test_restart_after_attention_does_not_repeat_cycle_or_judgment(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    monkeypatch.setenv("IF_NEWS_BOT_REACTION_DELAY_MIN", "12")
    monkeypatch.setenv("IF_NEWS_BOT_REACTION_DELAY_MAX", "12")
    random.seed(20261219)
    h = timed_news_room(
        "stability-restart",
        players={"alice": 100_000.0, "host": 100_000.0},
        clock=t(0),
    )
    _card, variant = h.create_material(
        actor="alice", at=t(0), symbol="BLUEGOLD", text="BREAKING: BLUEGOLD 兑付暂停。", direction="DOWN"
    )
    _forward(h, variant, ["bot:ret:1"], "stable-restart-1")
    for at in (6, 16, 30, 70):
        h.set_clock(t(at))
        h.tick_at(t(at), limit=300)
    cycles_before = len(h.tasks(kind="NEWS_ATTENTION_CYCLE"))
    reaction_before = len(h.reaction_tasks())
    orders_before = len(h.bot_orders())
    assert cycles_before == 1 and reaction_before == 1
    h.restart()
    for at in (70, 80):
        h.set_clock(t(at))
        h.tick_at(t(at), limit=300)
    assert len(h.tasks(kind="NEWS_ATTENTION_CYCLE")) == cycles_before
    assert len(h.reaction_tasks()) == reaction_before
    assert len(h.bot_orders()) == orders_before
    receipt = h.query(
        "SELECT first_read_at, first_judged_at FROM news_receipt_ledger WHERE user_id='bot:ret:1' AND variant_id=?",
        (variant,),
    )[0]
    assert receipt["first_read_at"] and receipt["first_judged_at"]


def test_two_rooms_do_not_share_attention_tasks_orders_or_budget(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    random.seed(20261219)
    a = timed_news_room("stability-room-a", players={"alice": 100_000.0, "host": 100_000.0}, clock=t(0))
    b = timed_news_room("stability-room-b", players={"alice": 100_000.0, "host": 100_000.0}, clock=t(0))
    _ca, va = a.create_material(
        actor="alice", at=t(0), symbol="BLUEGOLD", text="BREAKING: BLUEGOLD 兑付暂停。", direction="DOWN"
    )
    _cb, vb = b.create_material(
        actor="alice", at=t(0), symbol="BLUEGOLD", text="BREAKING: BLUEGOLD 兑付暂停。", direction="DOWN"
    )
    _forward(a, va, ["bot:ret:1"], "room-a-forward")
    _forward(b, vb, ["bot:ret:1"], "room-b-forward")
    for h in (a, b):
        for at in (6, 16, 70):
            h.set_clock(t(at))
            h.tick_at(t(at), limit=300)
    assert len(a.tasks(kind="NEWS_ATTENTION_CYCLE")) == 1
    assert len(b.tasks(kind="NEWS_ATTENTION_CYCLE")) == 1
    assert len(a.reaction_tasks()) == 1 and len(b.reaction_tasks()) == 1
    assert not a.query("SELECT 1 FROM news_deliveries WHERE variant_id = ?", (vb,))
    assert not b.query("SELECT 1 FROM news_deliveries WHERE variant_id = ?", (va,))


def test_manual_forward_different_request_keys_cannot_bypass_variant_edge_cap(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MIN", "10")
    monkeypatch.setenv("IF_NEWS_ATTENTION_CYCLE_MAX", "10")
    monkeypatch.setenv("IF_NEWS_NATURAL_FORWARD_PROBABILITY", "0")
    monkeypatch.setenv("IF_NEWS_NATURAL_MAX_EDGES_PER_VARIANT", "4")
    random.seed(20261219)
    h = timed_news_room(
        "stability-edge-cap",
        players={"alice": 100_000.0, "host": 100_000.0},
        clock=t(0),
    )
    _card, variant = h.create_material(
        actor="alice", at=t(0), symbol="BLUEGOLD", text="BREAKING: BLUEGOLD 兑付暂停。", direction="DOWN"
    )
    # Four fresh-key manual edges consume the cap (one target each).
    for idx in range(4):
        _forward(h, variant, [f"bot:ret:{(idx % 3) + 1}"], f"cap-{idx}")
    edges = h.query("SELECT COUNT(*) AS c FROM news_forward_edges WHERE variant_id = ?", (variant,))[0]["c"]
    assert edges == 4
    # A fifth fresh key is rejected; a replay of an earlier key stays idempotent
    # and does not add an edge even though the cap is now full.
    rejected = h.env.request(
        "POST",
        "/news/forward",
        room=h.room,
        actor="user:alice",
        headers={"Idempotency-Key": "cap-5"},
        json={"variant_id": variant, "to_player_ids": ["bot:ret:1"], "request_key": "cap-5"},
        expect=409,
    )
    assert rejected.json().get("detail")
    replay = _forward(h, variant, ["bot:ret:1"], "cap-0")
    assert replay["count"] >= 1
    edges_after = h.query("SELECT COUNT(*) AS c FROM news_forward_edges WHERE variant_id = ?", (variant,))[0]["c"]
    assert edges_after == 4
