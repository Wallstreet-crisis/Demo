"""HTTP surface tests for /history/*: real tokens, observer scoping, replay,
stable pagination, public-vs-private split and two-room isolation."""
from __future__ import annotations

import json
from datetime import timedelta

from ifrontier.services import news_history, observer_history
from news_history_support import (  # noqa: F401
    START,
    _isolated_history_world,
    history_env,
)


def _t(seconds: float):
    return START + timedelta(seconds=float(seconds))


def test_history_routes_require_real_token_and_reject_overrides(history_env):
    w = history_env
    w.set_now(_t(0))
    _card, v = w.emit_card("user:carol", "鉴权测试稿", symbols=("AAA",))
    w.deliver(v, "user:alice")
    w.set_now(_t(10))

    routes = [
        ("/history/current", {}),
        ("/history/changes", {}),
        ("/history/state", {}),
        ("/history/items", {"view": "time"}),
        ("/history/at", {"as_of": w.now.isoformat()}),
        ("/history/experiences", {}),
        ("/history/chronicle", {}),
        ("/history/review", {}),
        ("/history/offline", {}),
    ]
    # No token / forged token / wrong-room token -> 401.
    for path, params in routes:
        resp = w.client.get(path, params=params, headers={"X-Room-Id": w.room})
        assert resp.status_code == 401, (path, resp.status_code, resp.text)
        forged = w.client.get(
            path,
            params=params,
            headers={"X-Room-Id": w.room, "X-Player-Token": "forged.token"},
        )
        assert forged.status_code == 401, (path, forged.status_code)
        # Admin token is not a player token for /history.
        admin = w.client.get(
            path,
            params=params,
            headers={"X-Room-Id": w.room, "X-Admin-Token": "nope"},
        )
        assert admin.status_code == 401, (path, admin.status_code)

    # The observer is derived from the token; foreign identity params are refused.
    for key, value in (
        ("observer", "user:bob"),
        ("observer_id", "user:bob"),
        ("account_id", "user:bob"),
        ("player_id", "user:bob"),
        ("target_player", "user:bob"),
    ):
        resp = w.client.get("/history/current", params={key: value}, headers=w.auth("user:alice"))
        assert resp.status_code in {400, 403}, (key, resp.status_code, resp.text)

    # Time overrides are refused on every normal route; only /history/at accepts as_of.
    for key in ("now", "current_time", "tick_at"):
        for path, params in routes:
            if path == "/history/at":
                continue
            resp = w.client.get(
                path, params={**params, key: w.now.isoformat()}, headers=w.auth("user:alice")
            )
            assert resp.status_code == 400, (path, key, resp.status_code)
    resp = w.client.get(
        "/history/at",
        params={"as_of": w.now.isoformat(), "now": w.now.isoformat()},
        headers=w.auth("user:alice"),
    )
    assert resp.status_code == 400
    resp = w.client.get("/history/at", headers=w.auth("user:alice"))
    assert resp.status_code == 400  # as_of required
    resp = w.client.get(
        "/history/at", params={"as_of": "not-a-date"}, headers=w.auth("user:alice")
    )
    assert resp.status_code == 400

    # Invalid cursors / views / targets are generic 400/404; writes are not routed.
    assert w.client.get("/history/items", params={"view": "time", "cursor": "abc"}, headers=w.auth("user:alice")).status_code == 400
    assert w.client.get("/history/items", params={"view": "bogus"}, headers=w.auth("user:alice")).status_code == 400
    assert w.client.get("/history/items", params={"view": "company"}, headers=w.auth("user:alice")).status_code == 400
    assert w.client.get("/history/items", params={"view": "event", "target": "nope"}, headers=w.auth("user:alice")).status_code == 404
    assert w.client.get("/history/offline", params={"since": "bad"}, headers=w.auth("user:alice")).status_code == 400
    assert w.client.post("/history/current", headers=w.auth("user:alice")).status_code == 405
    # Unauthorised and missing targets are indistinguishable (no existence oracle).
    resp = w.client.get(
        "/history/items", params={"view": "event", "target": "nope"}, headers={"X-Room-Id": w.room, "X-Player-Token": "bad.token"}
    )
    assert resp.status_code == 401

    # A valid call returns the token actor as observer, never a query-supplied one.
    current = w.get("/history/current", "user:alice")
    assert current["observer"] == "user:alice"
    # Bob has no private receipt; alice's private item is not visible to him.
    bob = w.get("/history/items", "user:bob", view="time")
    assert "鉴权测试稿" not in json.dumps(bob, ensure_ascii=False)


def test_replay_cutoff_and_later_learned_over_http(history_env):
    w = history_env
    fact_key = "world:bank:harbor:redemption-suspended"
    w.set_now(_t(0))
    w.record_fact(fact_key, subject="bank:harbor", occurred_at=_t(0), scope=("AAA", "bank:harbor"))
    w.set_now(_t(60))
    _card, private = w.emit_card("user:bob", "内部通报：港区银行暂停兑付", symbols=("AAA",))
    w.set_now(_t(120))
    w.deliver(private, "user:alice")
    w.set_now(_t(180))
    w.publish_fact(fact_key, at=_t(180), summary="港区银行暂停兑付")
    w.set_now(_t(240))
    w.record_fact(
        fact_key,
        subject="bank:harbor",
        occurred_at=_t(0),
        scope=("AAA", "bank:harbor"),
        attributes={"corrected": True},
        corrects=True,
    )
    w.publish_fact(fact_key, at=_t(240), summary="更正：港区银行暂停兑付范围有限")
    w.set_now(_t(300))

    # Early replay: no items, no hint of the private material or hidden fact.
    early = w.get("/history/at", "user:alice", as_of=_t(90).isoformat())
    assert early["items"] == []
    assert "暂停兑付" not in json.dumps(early, ensure_ascii=False)
    assert "HIDDEN-TRUTH-MARKER" not in json.dumps(early, ensure_ascii=False)
    assert early["clamped_to_now"] is False

    # Before public report: only the private receipt (known at t+120).
    before_public = w.get(
        "/history/at", "user:alice", as_of=_t(150).isoformat(), include_later="1"
    )
    assert [it["kind"] for it in before_public["items"]] == ["news"]
    assert before_public["items"][0]["variant_id"] == private
    assert before_public["items"][0]["known_at"] == _t(120).isoformat()
    later = before_public["later_learned"]
    assert later, "public report + correction were learned later"
    assert all(it["kind"] in {"fact_report", "fact_correction", "news"} for it in later)
    assert any(it["kind"] == "fact_report" for it in later)
    assert any(it["kind"] == "fact_correction" for it in later)
    # The early page never mixes the later items into items.
    assert "fact_report" not in [it["kind"] for it in before_public["items"]]
    assert "更正" not in json.dumps(before_public["items"], ensure_ascii=False)
    # Without include_later, later_learned is absent entirely.
    strict = w.get("/history/at", "user:alice", as_of=_t(150).isoformat())
    assert "later_learned" not in strict

    # After correction: public report + its broadcast + private report +
    # correction + correction broadcast; the four timepoints are preserved.
    full = w.get("/history/at", "user:alice", as_of=_t(270).isoformat())
    kinds = sorted(it["kind"] for it in full["items"])
    assert kinds == ["fact_correction", "fact_report", "news", "news", "news"]
    report = next(it for it in full["items"] if it["kind"] == "fact_report")
    correction = next(it for it in full["items"] if it["kind"] == "fact_correction")
    assert report["occurred_at"] == _t(0).isoformat()
    assert report["known_at"] == _t(180).isoformat()
    assert correction["known_at"] == _t(240).isoformat()
    assert correction["occurred_at"] == _t(0).isoformat()

    # Future as_of is clamped to the room clock (never reads beyond "now").
    future = w.get("/history/at", "user:alice", as_of=_t(99999).isoformat())
    assert future["clamped_to_now"] is True
    assert future["as_of"] == _t(300).isoformat()

    # Public chronicle over HTTP has one event, no private receipt / truth.
    chron = w.get("/history/chronicle", "user:alice")
    assert len(chron["events"]) == 1
    assert chron["events"][0]["state"] == "active"
    assert chron["events"][0]["correction_count"] == 1
    chron_blob = json.dumps(chron, ensure_ascii=False)
    assert "内部通报" not in chron_blob
    assert "HIDDEN-TRUTH-MARKER" not in chron_blob
    bob_chron = w.get("/history/chronicle", "user:bob")
    assert json.dumps(
        {k: v for k, v in bob_chron.items() if k != "observer"}, sort_keys=True
    ) == json.dumps(
        {k: v for k, v in chron.items() if k != "observer"}, sort_keys=True
    )


def test_pagination_stable_for_items_at_and_offline(history_env):
    w = history_env
    w.set_now(_t(0))
    variants = []
    for i in range(6):
        at = _t(10 + i)
        w.set_now(at)
        _card, v = w.emit_card("user:carol", f"连续报道第 {i + 1} 则", symbols=("AAA",))
        w.receipt_deliver(v, "user:alice", plan_id="page-test", step_id=f"step-{i}")
        variants.append(v)
    w.set_now(_t(40))

    def walk(path, key="items", **params):
        seen = []
        pages = []
        cursor = None
        for _ in range(10):
            query = dict(params)
            if cursor:
                query["cursor"] = cursor
            page = w.get(path, "user:alice", **query)
            pages.append(page)
            seen.extend(it["item_id"] for it in page[key])
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
            assert cursor
        return seen, pages

    # items: 3 pages of 2; stable cursor; no duplicates/omissions.
    seen, pages = walk("/history/items", view="time", limit=2)
    assert len(seen) == len(set(seen)) == 6
    assert all(len(p["items"]) <= 2 for p in pages)
    first_cursor = pages[0]["next_cursor"]
    replay = w.get("/history/items", "user:alice", view="time", limit=2, cursor=first_cursor)
    assert [it["item_id"] for it in replay["items"]] == [it["item_id"] for it in pages[1]["items"]]
    assert replay["next_cursor"] == pages[1]["next_cursor"]
    # at: paginated replay over the same six items.
    cutoff = _t(39).isoformat()
    seen_at, pages_at = walk("/history/at", as_of=cutoff, limit=2)
    assert len(seen_at) == len(set(seen_at)) == 6
    assert all(len(p["items"]) <= 2 for p in pages_at)

    # offline: paginated changes since t+0; stable cursor.
    seen_off, pages_off = walk("/history/offline", key="changes", since=_t(0).isoformat(), limit=2)
    assert len(seen_off) == len(set(seen_off)) == 6
    old_cursor = pages_off[0]["next_cursor"]
    replay_off = w.get(
        "/history/offline", "user:alice", since=_t(0).isoformat(), limit=2, cursor=old_cursor
    )
    assert [it["item_id"] for it in replay_off["changes"]] == [
        it["item_id"] for it in pages_off[1]["changes"]
    ]
    assert replay_off["next_cursor"] == pages_off[1]["next_cursor"]

    # Keyset stability: a newer record added after page 1 does not shift page 2.
    w.set_now(_t(50))
    _card, newer = w.emit_card("user:carol", "更新的一则后续报道", symbols=("AAA",))
    w.receipt_deliver(newer, "user:alice", plan_id="page-test", step_id="step-new")
    replay2 = w.get("/history/items", "user:alice", view="time", limit=2, cursor=first_cursor)
    assert [it["item_id"] for it in replay2["items"]] == [it["item_id"] for it in pages[1]["items"]]
    assert replay2["next_cursor"] == pages[1]["next_cursor"]

    # Cursors are scoped: one view's cursor cannot be replayed on another view.
    assert w.client.get(
        "/history/items", params={"view": "company", "target": "AAA", "cursor": first_cursor}, headers=w.auth("user:alice")
    ).status_code == 400
    assert w.client.get(
        "/history/at", params={"as_of": cutoff, "cursor": first_cursor}, headers=w.auth("user:alice")
    ).status_code == 400


def test_public_chronicle_vs_personal_review_and_views_over_http(history_env):
    w = history_env
    w.set_now(_t(0))
    fact_key = "world:aaa:earnings"
    w.record_fact(fact_key, subject="company:AAA", occurred_at=_t(0), scope=("AAA",))
    w.publish_fact(fact_key, at=_t(10), summary="AAA 发布财报")
    _card, private = w.emit_card(
        "user:carol", "私下传言：AAA 即将拿到大单", symbols=("AAA",), visible_claim={"impact_map": {"AAA": "UP"}}
    )
    w.set_now(_t(20))
    w.deliver(private, "user:alice")
    w.set_now(_t(30))
    w.trade("AAA", buyer="user:alice", seller="user:bob", price=10.5, quantity=5, at=_t(30))
    w.set_now(_t(60))

    def _public(payload):
        return {k: v for k, v in payload.items() if k != "observer"}

    chron_a = _public(w.get("/history/chronicle", "user:alice"))
    chron_b = _public(w.get("/history/chronicle", "user:bob"))
    assert json.dumps(chron_a, sort_keys=True) == json.dumps(chron_b, sort_keys=True)
    chron_blob = json.dumps(chron_a, ensure_ascii=False)
    assert "AAA 发布财报" in chron_blob
    assert "私下传言" not in chron_blob
    assert "买入 AAA" not in chron_blob
    assert "HIDDEN-TRUTH-MARKER" not in chron_blob

    review_a = w.get("/history/review", "user:alice")
    review_b = w.get("/history/review", "user:bob")
    assert review_a["no_llm"] is True
    assert "私下传言" in json.dumps(review_a, ensure_ascii=False)
    assert "买入 AAA" in review_a["text"]
    assert "买入 AAA" not in review_b["text"]
    assert "私下传言" not in json.dumps(review_b, ensure_ascii=False)
    assert "HIDDEN-TRUTH-MARKER" not in json.dumps(review_a, ensure_ascii=False)

    # Company view: public fact + own trade, no private rumor.
    company = w.get("/history/items", "user:alice", view="company", target="AAA", limit=50)
    kinds = {it["kind"] for it in company["items"]}
    assert "fact_report" in kinds and "trade" in kinds
    # Alice's own company view includes the private rumor she received.
    assert "私下传言" in json.dumps(company, ensure_ascii=False)
    # Same company view for bob shows only his own side (he was the seller),
    # never alice's buy; each participant sees only their own ledger rows.
    bob_company = w.get("/history/items", "user:bob", view="company", target="AAA", limit=50)
    assert all("买入 AAA" not in str(it.get("text") or "") for it in bob_company["items"])
    assert any(
        it["kind"] == "trade" and "卖出 AAA" in str(it.get("text") or "")
        for it in bob_company["items"]
    )
    # Another observer's private news never leaks through person view.
    bob_person = w.get("/history/items", "user:bob", view="person", target="user:carol", limit=50)
    assert "私下传言" not in json.dumps(bob_person, ensure_ascii=False)

    # Event view: public fact timeline + the related private item for alice only.
    event_alice = w.get("/history/items", "user:alice", view="event", target=f"fact:{fact_key}", limit=50)
    assert event_alice["event"]["event_key"] == f"event:{fact_key}"
    assert any(it["kind"] == "fact_report" for it in event_alice["items"])
    event_bob = w.get("/history/items", "user:bob", view="event", target=f"fact:{fact_key}", limit=50)
    assert "私下传言" not in json.dumps(event_bob, ensure_ascii=False)
    assert "私下传言" not in json.dumps(w.get("/history/changes", "user:bob"), ensure_ascii=False)
    assert "私下传言" not in json.dumps(w.get("/history/state", "user:bob"), ensure_ascii=False)

    # State: public state only; obligations/orders are alice's own.
    state_a = w.get("/history/state", "user:alice")
    assert state_a["observer"] == "user:alice"
    assert "AAA 发布财报" in state_a["public_state"]["text"]
    state_b = w.get("/history/state", "user:bob")
    assert state_a["positions"].get("AAA") == 5.0 and state_b["positions"].get("AAA") is None
    # Experiences: alice sees her trade; bob does not.
    exp_a = w.get("/history/experiences", "user:alice")
    assert any(it["kind"] == "trade" for it in exp_a["items"])
    assert "私下传言" not in json.dumps(exp_a, ensure_ascii=False)
    exp_b = w.get("/history/experiences", "user:bob")
    assert all(it["kind"] != "trade" or "买入 AAA" not in it["text"] for it in exp_b["items"])


def test_two_observers_and_two_rooms_do_not_cross_read(history_env, tmp_path, monkeypatch):
    w = history_env
    w.set_now(_t(0))
    _card, private = w.emit_card("user:carol", "只给一号房 alice 的私密稿", symbols=("AAA",))
    w.deliver(private, "user:alice")
    w.set_now(_t(10))
    for path, params in (
        ("/history/items", {"view": "time"}),
        ("/history/current", {}),
        ("/history/at", {"as_of": _t(5).isoformat()}),
        ("/history/offline", {"since": _t(0).isoformat()}),
    ):
        bob = w.get(path, "user:bob", **params)
        assert "只给一号房" not in json.dumps(bob, ensure_ascii=False), path
    alice = w.get("/history/items", "user:alice", view="time")
    assert "只给一号房" in json.dumps(alice, ensure_ascii=False)

    # Second completely separate room, same actor name, same wall clock.
    (tmp_path / "room2").mkdir()
    with _isolated_history_world(tmp_path / "room2", monkeypatch) as w2:
        w2.set_now(_t(0))
        _card2, private2 = w2.emit_card("user:carol", "只给二号房 alice 的私密稿", symbols=("AAA",))
        w2.deliver(private2, "user:alice")
        w2.set_now(_t(10))
        items2 = w2.get("/history/items", "user:alice", view="time", limit=50)
        blob2 = json.dumps(items2, ensure_ascii=False)
        assert "只给二号房" in blob2
        assert "只给一号房" not in blob2
        assert private not in blob2
        current2 = w2.get("/history/current", "user:alice")
        assert "只给一号房" not in json.dumps(current2, ensure_ascii=False)
        chron2 = w2.get("/history/chronicle", "user:alice")
        assert "只给" not in json.dumps(chron2, ensure_ascii=False)
        # A room-1 token is not valid in room 2.
        cross = w2.client.get(
            "/history/current",
            headers={"X-Room-Id": w2.room, "X-Player-Token": w.tokens["user:alice"]},
        )
        assert cross.status_code == 401

    # Switch the process back to room 1 (nested monkeypatch changes stay active
    # until test teardown unless reactivated) and verify room 2 items never appear.
    w.reactivate()
    w.set_now(_t(10))
    items1 = w.get("/history/items", "user:alice", view="time", limit=50)
    blob1 = json.dumps(items1, ensure_ascii=False)
    assert "只给一号房" in blob1
    assert "只给二号房" not in blob1
    assert private2 not in blob1


def test_ten_thousand_reposts_history_page_is_bounded(history_env):
    w = history_env
    w.set_now(_t(0))
    _card, base = w.emit_card("user:carol", "同一热点被反复转载", symbols=("AAA",))
    w.deliver(base, "user:alice")
    w.set_now(_t(10))
    # 10k repeat exposures of the same version for alice (volume fixture).
    from test_news_reader_context import _bulk_receipts

    _bulk_receipts(w, base, "user:alice", 10_000, start=_t(1), end=_t(9))
    w.set_now(_t(20))
    import time

    t0 = time.perf_counter()
    items = w.get("/history/items", "user:alice", view="time", limit=20)
    elapsed = time.perf_counter() - t0
    assert len(items["items"]) == 1  # one version, ten thousand exposures
    assert items["items"][0]["variant_id"] == base
    assert items["items"][0]["known_at"] == _t(0).isoformat()
    assert elapsed < 2.0, f"bounded history page took {elapsed:.3f}s"
    # Current view / at replay remain bounded too.
    t0 = time.perf_counter()
    current = w.get("/history/current", "user:alice", symbols="AAA")
    at = w.get("/history/at", "user:alice", as_of=_t(20).isoformat())
    assert time.perf_counter() - t0 < 2.0
    assert len(current["topics"]) <= 3
    assert len(at["items"]) == 1
