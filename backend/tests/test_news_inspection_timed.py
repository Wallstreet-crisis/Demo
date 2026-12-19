"""Design 28 M3: delayed patch inspection, no early reveal, idempotent result."""
from __future__ import annotations

import random

import pytest

from news_time_legacy import assert_timing_mode
from news_time_support import t, timed_news_room

from ifrontier.services import news_inspection


def test_inspection_is_pending_until_due_then_ready_and_idempotent(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_INSPECTION_DELAY_MIN", "8")
    monkeypatch.setenv("IF_NEWS_INSPECTION_DELAY_MAX", "8")
    random.seed(20261219)
    h = timed_news_room(
        "m3-inspect",
        players={"alice": 100_000.0, "bob": 100_000.0, "host": 100_000.0},
        clock=t(0),
    )
    card, root = h.create_material(
        actor="alice",
        at=t(0),
        symbol="BLUEGOLD",
        text="原始版本：BLUEGOLD 主干线路正常，兑付正常，市场稳定。",
        direction="UP",
    )
    child = h.create_variant(
        card,
        actor="alice",
        at=t(0),
        parent_variant_id=root,
        text="改写版本：BLUEGOLD 主干线路中断，兑付暂停，市场预期恶化。",
        direction="DOWN",
    )
    # Bob is a private reader of the child version only (not author, not a
    # reader of the parent), so the inspection is a real paid hidden-layer read.
    h.deliver(child, "bob", at=t(0), from_actor="alice", reason="PRIVATE_SHARE")
    quote = h.env.request(
        "POST",
        "/news/patches/quote",
        room=h.room,
        actor="bob",
        json={
            "variant_id": child,
            "player_id": "bob",
            "layer": 1,
            "window_start": 0,
            "window_length": 12,
        },
    ).json()
    assert quote["cost_cents"] > 0 and quote["edit_units"] > 0
    cash_before = h.cash("user:bob")
    accepted = h.env.request(
        "POST",
        "/news/patches/commit",
        room=h.room,
        actor="bob",
        headers={"Idempotency-Key": "inspect-delay-1"},
        json={
            "variant_id": child,
            "player_id": "bob",
            "layer": 1,
            "window_start": 0,
            "window_length": 12,
            "quote_id": quote["quote_id"],
            "max_spend_cash": 1000.0,
        },
    )
    body = accepted.json()
    assert body["status"] == "PENDING"
    assert body["ready_at"] == t(8).isoformat()
    assert body["inspection_id"]
    assert "window_text" not in body or body["window_text"] == ""
    assert body["differences"] == []
    assert body["digest"] in ("", None)
    assert h.cash("user:bob") == pytest.approx(cash_before - body["cost_cash"])
    # Task is durable and due at ready_at; no reveal yet.
    tasks = h.tasks(kind="NEWS_INSPECTION_COMPLETE")
    assert len(tasks) == 1 and tasks[0]["status"] == "PENDING" and tasks[0]["due_at"] == t(8).isoformat()
    early = h.env.request(
        "GET",
        f"/news/patches/inspections/{body['inspection_id']}",
        room=h.room,
        actor="bob",
        expect=(200, 202),
    )
    assert early.status_code == 202
    early_body = early.json()
    assert early_body["status"] == "PENDING"
    assert "window_text" not in early_body and "differences" not in early_body

    # Pause: clock due instant passes without completing or revealing.
    h.pause()
    h.set_clock(t(8))
    h.tick_at(t(8), limit=200)
    early2 = h.env.request(
        "GET",
        f"/news/patches/inspections/{body['inspection_id']}",
        room=h.room,
        actor="bob",
        expect=(200, 202),
    )
    assert early2.status_code == 202
    h.resume()
    # Restart between accept and completion: task/state survive.
    h.restart()
    h.set_clock(t(8))
    h.tick_at(t(8), limit=200)
    done = h.env.request(
        "GET",
        f"/news/patches/inspections/{body['inspection_id']}",
        room=h.room,
        actor="bob",
        expect=(200, 202),
    )
    assert done.status_code == 200
    done_body = done.json()
    assert done_body["status"] == "READY"
    assert done_body["window_text"]
    assert done_body["differences"]
    assert done_body["digest"]
    # Result query is idempotent and charges nothing.
    cash_after = h.cash("user:bob")
    again = h.env.request(
        "GET",
        f"/news/patches/inspections/{body['inspection_id']}",
        room=h.room,
        actor="bob",
        expect=200,
    ).json()
    assert again["window_text"] == done_body["window_text"]
    assert again["digest"] == done_body["digest"]
    assert h.cash("user:bob") == pytest.approx(cash_after)
    # The accept idempotency record replays the pending envelope, not a second
    # charge/task; a fresh quote cannot re-buy the same already-delivered reveal.
    replay = h.env.request(
        "POST",
        "/news/patches/commit",
        room=h.room,
        actor="bob",
        headers={"Idempotency-Key": "inspect-delay-1"},
        json={
            "variant_id": child,
            "player_id": "bob",
            "layer": 1,
            "window_start": 0,
            "window_length": 12,
            "quote_id": quote["quote_id"],
            "max_spend_cash": 1000.0,
        },
        expect=(200, 409),
    )
    if replay.status_code == 200:
        assert replay.headers.get("idempotent-replayed") == "true"
    assert h.cash("user:bob") == pytest.approx(cash_after)
    assert len(h.tasks(kind="NEWS_INSPECTION_COMPLETE")) == 1


def test_pending_inspection_does_not_grant_coverage_or_leak_to_other_reader(timed_news_room, monkeypatch):
    assert_timing_mode("timed")
    monkeypatch.setenv("IF_NEWS_INSPECTION_DELAY_MIN", "10")
    monkeypatch.setenv("IF_NEWS_INSPECTION_DELAY_MAX", "10")
    random.seed(20261219)
    h = timed_news_room("m3-inspect-nocov", players={"alice": 100_000.0, "bob": 100_000.0, "host": 100_000.0}, clock=t(0))
    card, root = h.create_material(
        actor="alice", at=t(0), symbol="BLUEGOLD", text="原始版本：BLUEGOLD 兑付正常。", direction="UP"
    )
    child = h.create_variant(
        card,
        actor="alice",
        at=t(0),
        parent_variant_id=root,
        text="改写版本：BLUEGOLD 兑付暂停，市场预期恶化。",
        direction="DOWN",
    )
    # Alice is the author; bob reads only the child privately and pays for the
    # hidden-layer inspection; coverage belongs to bob, not alice.
    h.deliver(child, "bob", at=t(0), from_actor="alice", reason="PRIVATE_SHARE")
    quote = h.env.request(
        "POST",
        "/news/patches/quote",
        room=h.room,
        actor="bob",
        json={"variant_id": child, "player_id": "bob", "layer": 1, "window_start": 0, "window_length": 12},
    ).json()
    accepted = h.env.request(
        "POST",
        "/news/patches/commit",
        room=h.room,
        actor="bob",
        json={
            "variant_id": child,
            "player_id": "bob",
            "layer": 1,
            "window_start": 0,
            "window_length": 12,
            "quote_id": quote["quote_id"],
        },
    ).json()
    inspection_id = accepted["inspection_id"]
    # Coverage table is still empty for this pending inspection.
    rows = h.query(
        "SELECT COUNT(*) AS c FROM news_patch_coverage WHERE account_id = 'user:bob' AND variant_id = ?",
        (child,),
    )
    assert rows[0]["c"] == 0
    # The author (alice) cannot query bob's pending paid result.
    other = h.env.request(
        "GET",
        f"/news/patches/inspections/{inspection_id}",
        room=h.room,
        actor="alice",
        expect=404,
    )
    assert other.status_code == 404
