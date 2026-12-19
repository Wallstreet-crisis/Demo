"""Service-level history tests: replay cutoffs, public chronicle, review,
offline summary, restart consistency."""
from __future__ import annotations

import json
from datetime import timedelta

from ifrontier.infra.sqlite.db import close_connection
from ifrontier.services import news_history, news_lifecycle, observer_history
from news_history_support import START, history_env  # noqa: F401


def _t(seconds: float):
    return START + timedelta(seconds=float(seconds))


def test_replay_four_timepoints_never_knows_truth_early(history_env):
    w = history_env
    fact_key = "world:bank:harbor:redemption-suspended"
    w.set_now(_t(0))
    w.record_fact(
        fact_key,
        kind="WORLD_EVENT",
        subject="bank:harbor",
        occurred_at=_t(0),
        scope=("AAA", "bank:harbor"),
        evidence={"secret": "HIDDEN-TRUTH-MARKER"},
    )
    # t1: first exposure = private material exists (not yet delivered, not public).
    w.set_now(_t(60))
    _card, private = w.emit_card(
        "user:bob", "内部通报：港区银行暂停兑付", symbols=("AAA",)
    )
    # t2: the observer actually receives it.
    w.set_now(_t(120))
    w.deliver(private, "user:alice")
    # t3: public report (approved disclosure, public broadcast).
    w.set_now(_t(180))
    pub = w.publish_fact(
        fact_key,
        at=_t(180),
        summary="港区银行暂停兑付",
        public_attributes={"bank": "harbor", "status": "suspended"},
    )
    # t4: a later public correction of the same fact.
    w.set_now(_t(240))
    w.record_fact(
        fact_key,
        kind="WORLD_EVENT",
        subject="bank:harbor",
        occurred_at=_t(0),
        scope=("AAA", "bank:harbor"),
        attributes={"scope_detail": "corrected"},
        evidence={"secret": "HIDDEN-TRUTH-MARKER-2"},
        corrects=True,
    )
    w.publish_fact(fact_key, at=_t(240), summary="更正：港区银行暂停兑付范围有限")

    # (1) Before the material was delivered, nothing is known: neither the
    # private first exposure nor the not-yet-public fact may appear.
    at_early = w.set_now(_t(90))
    early = news_history.get_known_at("user:alice", as_of=at_early, now=_t(300))
    assert early["items"] == []
    assert news_lifecycle.evaluate_fact_lifecycle(fact_key, now=at_early) is None

    # (2) After receipt but before the public report: only the private material.
    at_receipt = w.set_now(_t(150))
    receipt = news_history.get_known_at("user:alice", as_of=at_receipt, now=_t(300))
    assert [it["kind"] for it in receipt["items"]] == ["news"]
    item = receipt["items"][0]
    assert item["variant_id"] == private
    assert item["known_at"] == _t(120).isoformat()
    assert item["published_at"] == _t(60).isoformat()
    assert item["public_at"] is None and item["visibility"] == "PRIVATE"
    assert "暂停兑付" in item["text"]
    assert "HIDDEN-TRUTH-MARKER" not in json.dumps(receipt, ensure_ascii=False)
    assert fact_key not in json.dumps(receipt, ensure_ascii=False)
    # Also the private material replay does not reveal the fact's occurrence
    # time through fact items: no fact item exists yet.
    assert not any(str(it["kind"]).startswith("fact") for it in receipt["items"])

    # (3) After the public report (t3) but before the correction (t4).
    at_public = w.set_now(_t(210))
    public = news_history.get_known_at("user:alice", as_of=at_public, now=_t(300))
    kinds = sorted(it["kind"] for it in public["items"])
    # The approved public report is also delivered as a public news broadcast,
    # so the public view has the fact report plus the report's news variant;
    # the private internal report from t+120 is still there too.
    assert kinds == ["fact_report", "news", "news"]
    fact_items = [it for it in public["items"] if it["kind"] == "fact_report"]
    assert len(fact_items) == 1
    fact_item = fact_items[0]
    assert fact_item["occurred_at"] == _t(0).isoformat()  # fact occurrence date
    assert fact_item["known_at"] == _t(180).isoformat()
    assert fact_item["disclosed_at"] == _t(180).isoformat()
    assert fact_item["relation"] == "REPORTS"
    assert "暂停兑付" in fact_item["text"]
    # The correction does not exist yet at this cutoff.
    assert "更正" not in json.dumps(public["items"], ensure_ascii=False)
    # public chronicle at this cutoff: one active event, no correction count.
    chron_t3 = news_history.build_public_chronicle(now=at_public)
    assert len(chron_t3["events"]) == 1
    ev = chron_t3["events"][0]
    assert ev["state"] == "active" and ev["report_count"] == 1
    assert ev["correction_count"] == 0

    # (4) After the correction: a separate, later item; earlier state is kept.
    at_corrected = w.set_now(_t(270))
    corrected = news_history.get_known_at(
        "user:alice", as_of=at_corrected, now=_t(300), include_later=True
    )
    kind_list = sorted(it["kind"] for it in corrected["items"])
    assert kind_list == ["fact_correction", "fact_report", "news", "news", "news"]
    corrections = [it for it in corrected["items"] if it["kind"] == "fact_correction"]
    assert len(corrections) == 1
    correction = corrections[0]
    assert correction["occurred_at"] == _t(0).isoformat()
    assert correction["known_at"] == _t(240).isoformat()
    assert correction["relation"] == "CORRECTS"
    assert "更正" in correction["text"]
    # Replaying an earlier cutoff still yields the earlier view (no back-fill).
    again_early = news_history.get_known_at(
        "user:alice", as_of=_t(150), now=_t(300), include_later=True
    )
    assert [it["kind"] for it in again_early["items"]] == ["news"]
    later = again_early["later_learned"]
    assert later and all("更正" in json.dumps(x, ensure_ascii=False) or "暂停兑付" in json.dumps(x, ensure_ascii=False) for x in later)
    assert "更正" not in json.dumps(again_early["items"], ensure_ascii=False)
    assert "更正" not in json.dumps(receipt["items"], ensure_ascii=False)
    chron_t4 = news_history.build_public_chronicle(now=at_corrected)
    assert len(chron_t4["events"]) == 1
    ev4 = chron_t4["events"][0]
    assert ev4["state"] == "active" and ev4["correction_count"] == 1
    assert ev4["report_count"] == 2  # report + correction, not two occurrences
    assert "HIDDEN-TRUTH-MARKER" not in json.dumps(chron_t4, ensure_ascii=False)
    assert pub["variant_id"] not in json.dumps(early, ensure_ascii=False)


def test_public_chronicle_two_wars_vs_ten_reports(history_env):
    w = history_env
    w.set_now(_t(0))
    war1, war2 = "world:war:1", "world:war:2"
    w.record_fact(war1, subject="world:war", occurred_at=_t(0), scope=("AAA", "world:war"), attributes={"template": "world-war", "seq": 1})
    w.record_fact(war2, subject="world:war", occurred_at=_t(0), scope=("AAA", "world:war"), attributes={"template": "world-war", "seq": 2})
    w.register_instance("world-war#1", template_key="world-war", occurred_fact_key=war1)
    w.register_instance("world-war#2", template_key="world-war", occurred_fact_key=war2)
    w.set_now(_t(10))
    pub1 = w.publish_fact(war1, at=_t(10), summary="第一次世界大战爆发")
    w.set_now(_t(20))
    pub2 = w.publish_fact(war2, at=_t(20), summary="第二次世界大战爆发")
    # Ten public rewrites/reports about the FIRST war on the same card.
    base_variant = pub1["variant_id"]
    for i in range(10):
        at = _t(30 + i)
        w.set_now(at)
        report = w.derive(base_variant, "user:alice", f"战况第 {i + 1} 次更新：战线变化", at=at)
        w.broadcast(report, at=at)
    # One private rewrite delivered only to alice must not count publicly.
    w.set_now(_t(60))
    private_only = w.derive(base_variant, "user:alice", "未公开的私密战况分析", at=w.now)
    w.deliver(private_only, "user:alice")

    w.set_now(_t(90))
    chron = news_history.build_public_chronicle(now=w.now)
    events = chron["events"]
    assert len(events) == 2  # two real wars -> two events, not 12
    by_instance = {e["instance"]["instance_id"]: e for e in events if e.get("instance")}
    assert set(by_instance) == {"world-war#1", "world-war#2"}
    first, second = by_instance["world-war#1"], by_instance["world-war#2"]
    assert first["state"] == "active" and second["state"] == "active"
    assert first["report_count"] == 11  # publication + ten public reports
    assert second["report_count"] == 1
    assert first["correction_count"] == 10  # derived rewrites linked to the same event
    assert first["first_public_at"] == _t(10).isoformat()
    assert second["first_public_at"] == _t(20).isoformat()
    assert first["event_key"] == "instance:world-war#1"
    blob = json.dumps(chron, ensure_ascii=False)
    assert "未公开的私密战况分析" not in blob
    assert "HIDDEN-TRUTH-MARKER" not in blob
    assert pub2["variant_id"] not in json.dumps(first, ensure_ascii=False)
    # Pagination is stable and keyed to public events only.
    page1 = news_history.build_public_chronicle(now=w.now, limit=1)
    assert len(page1["events"]) == 1 and page1["has_more"] is True
    page2 = news_history.build_public_chronicle(now=w.now, limit=1, cursor=page1["next_cursor"])
    assert len(page2["events"]) == 1 and page2["has_more"] is False
    assert {page1["events"][0]["event_key"], page2["events"][0]["event_key"]} == {
        "instance:world-war#1",
        "instance:world-war#2",
    }
    # A target filter returns only that event.
    one = news_history.build_public_chronicle(now=w.now, target="world-war#1")
    assert len(one["events"]) == 1 and one["events"][0]["event_key"] == "instance:world-war#1"


def test_chronicle_retraction_is_not_an_ended_state(history_env):
    w = history_env
    w.set_now(_t(0))
    false_fact = "world:bank:harbor:false-suspension"
    w.record_fact(false_fact, subject="bank:harbor", occurred_at=_t(0), scope=("AAA", "bank:harbor"))
    w.publish_fact(false_fact, at=_t(5), summary="传闻港区银行停兑")
    w.set_now(_t(30))
    w.retract_fact(false_fact, reason="announcement_was_wrong", at=_t(30), summary="更正：停兑公告系误报")
    w.set_now(_t(40))
    chron = news_history.build_public_chronicle(now=w.now)
    assert len(chron["events"]) == 1
    event = chron["events"][0]
    assert event["state"] == "retracted"
    assert event["ended_by"] is None
    assert event["retraction_count"] >= 1
    # An ended-by-successor fact is distinct from a retracted report.
    done = "world:port:harbor-7:closed"
    reopen = "world:port:harbor-7:reopened"
    w.record_fact(done, subject="port:harbor-7", occurred_at=_t(0), scope=("AAA", "port:harbor-7"))
    w.publish_fact(done, at=_t(5), summary="港口关闭")
    w.set_now(_t(20))
    w.record_fact(reopen, subject="port:harbor-7", occurred_at=_t(20), scope=("AAA", "port:harbor-7"), attributes={"ends_fact_key": done})
    w.publish_fact(reopen, at=_t(25), summary="港口重新开放", public_attributes={"ends_fact_key": done})
    w.set_now(_t(50))
    chron2 = news_history.build_public_chronicle(now=w.now)
    by_source = {(e.get("source") or {}).get("id"): e for e in chron2["events"]}
    assert by_source[done]["state"] == "ended" and by_source[done]["ended_by"] == reopen
    assert by_source[reopen]["state"] == "active"
    assert by_source[false_fact]["state"] == "retracted"


def test_review_and_public_chronicle_differ_and_no_omniscient_text(history_env):
    w = history_env
    w.set_now(_t(0))
    # Private rumor only alice receives.
    _card, private = w.emit_card(
        "user:carol",
        "私下传言：AAA 即将拿到大单",
        symbols=("AAA",),
        visible_claim={"impact_map": {"AAA": "UP"}},
    )
    w.set_now(_t(10))
    w.deliver(private, "user:alice")
    # Real trade by alice (seller bob holds the shares).
    w.set_now(_t(30))
    trade_result = w.trade("AAA", buyer="user:alice", seller="user:bob", price=10.5, quantity=5, at=_t(30))
    assert trade_result["buy"] and trade_result["buy"][0].executed_event is not None
    # A public fact about AAA disclosed AFTER alice's trade (later learned).
    fact_key = "world:aaa:big-order"
    w.set_now(_t(40))
    w.record_fact(fact_key, subject="company:AAA", occurred_at=_t(20), scope=("AAA",))
    w.publish_fact(fact_key, at=_t(45), summary="AAA 公告取得大额订单")

    w.set_now(_t(60))
    review = news_history.build_personal_review("user:alice", now=w.now)
    assert review["no_llm"] is True
    assert any(c["kind"] == "trade" and "买入 AAA" in c["text"] for c in review["choices"])
    assert "买入 AAA" in review["text"]
    assert review["later_learned"], "public disclosure after the trade should be listed"
    assert any("大额订单" in entry["text"] for entry in review["later_learned"])
    # Every later item is a public disclosure/report about the traded symbol;
    # the automatic public broadcast text may be the generic report line.
    assert all(
        entry["kind"] in {"fact_report", "fact_correction", "news", "company_disclosure"}
        for entry in review["later_learned"]
    )
    assert all(entry["at"] > _t(30).isoformat() for entry in review["later_learned"])
    assert "后来" in review["text"] and "大额订单" in review["text"]
    assert review["still_open"]["positions"].get("AAA") == 5.0
    assert "不作胜负评价" in review["text"]
    assert "永远禁止" not in review["text"] and "禁止做空" not in review["text"]
    assert "HIDDEN-TRUTH-MARKER" not in json.dumps(review, ensure_ascii=False)
    # Deterministic: same inputs -> identical review.
    again = news_history.build_personal_review("user:alice", now=w.now)
    assert json.dumps(again, ensure_ascii=False, sort_keys=True) == json.dumps(
        review, ensure_ascii=False, sort_keys=True
    )

    chron = news_history.build_public_chronicle(now=w.now)
    chron_blob = json.dumps(chron, ensure_ascii=False)
    review_blob = json.dumps(review, ensure_ascii=False)
    # Public chronicle has only public facts; private rumor and personal trade
    # never appear there, while the personal review contains them.
    assert "私下传言" not in chron_blob
    assert "买入 AAA" not in chron_blob
    assert "私下传言" in review_blob
    assert "大额订单" in chron_blob
    # Another observer's review is different (no personal trade/private receipt).
    other = news_history.build_personal_review("user:carol", now=w.now)
    assert "买入 AAA" not in other["text"]
    assert "私下传言" not in other["text"]


def test_personal_history_views_company_person_event_and_restart(history_env):
    w = history_env
    w.set_now(_t(0))
    fact_key = "world:aaa:earnings"
    w.record_fact(fact_key, subject="company:AAA", occurred_at=_t(0), scope=("AAA",))
    w.publish_fact(fact_key, at=_t(10), summary="AAA 发布财报")
    _card, private = w.emit_card("user:carol", "关于 AAA 的独立调查", symbols=("AAA",))
    w.set_now(_t(20))
    w.deliver(private, "user:alice")
    w.set_now(_t(30))
    w.trade("AAA", buyer="user:alice", seller="user:bob", price=11.0, quantity=2, at=_t(30))
    # Contract + margin call for alice (also a personal event).
    w.create_contract(
        "user:alice",
        "保证金补足协议",
        {"deadline_at": _t(400).isoformat()},
        parties=["user:alice", "user:carol"],
        sign=True,
    )
    w.set_now(_t(60))

    # company view: only AAA items; includes public disclosure + own trade.
    company = news_history.list_history("user:alice", view="company", target="AAA", now=w.now, limit=50)
    kinds = {it["kind"] for it in company["items"]}
    assert "fact_report" in kinds and "trade" in kinds
    assert all("AAA" in (it.get("symbols") or []) for it in company["items"])
    assert "BBB" not in json.dumps(company, ensure_ascii=False)
    # person view: self includes own trades; other person only public/contract.
    self_view = news_history.list_history("user:alice", view="person", target="user:alice", now=w.now, limit=50)
    assert any(it["kind"] == "trade" for it in self_view["items"])
    carol_view = news_history.list_history("user:alice", view="person", target="user:carol", now=w.now, limit=50)
    assert any(it["kind"] == "news" and it["author_id"] == "user:carol" for it in carol_view["items"])
    assert not any(it["kind"] == "trade" for it in carol_view["items"])
    # event view for the public fact: report + linked/related own items, plus summary.
    event_view = news_history.list_history("user:alice", view="event", target=f"fact:{fact_key}", now=w.now, limit=50)
    assert event_view["event"] is not None
    assert event_view["event"]["event_key"] == f"event:{fact_key}"
    assert any(it["kind"] == "fact_report" for it in event_view["items"])
    # Another observer cannot read alice's private delivery through event/person.
    bob_company = news_history.list_history("user:bob", view="company", target="AAA", now=w.now, limit=50)
    assert "独立调查" not in json.dumps(bob_company, ensure_ascii=False)
    # Foreign/missing event target is indistinguishable (404 at HTTP; error here).
    try:
        news_history.list_history("user:alice", view="event", target="does-not-exist", now=w.now)
        raise AssertionError("expected HistoryNotFoundError")
    except news_history.HistoryNotFoundError:
        pass

    # Restart consistency: closing the room connection does not change reads.
    before = {
        "current": news_history.get_current_view("user:alice", now=w.now),
        "company": news_history.list_history("user:alice", view="company", target="AAA", now=w.now, limit=20),
        "chronicle": news_history.build_public_chronicle(now=w.now),
        "review": news_history.build_personal_review("user:alice", now=w.now),
        "offline": news_history.build_offline_summary("user:alice", since=_t(0), now=w.now),
    }
    close_connection(w.room)
    after = {
        "current": news_history.get_current_view("user:alice", now=w.now),
        "company": news_history.list_history("user:alice", view="company", target="AAA", now=w.now, limit=20),
        "chronicle": news_history.build_public_chronicle(now=w.now),
        "review": news_history.build_personal_review("user:alice", now=w.now),
        "offline": news_history.build_offline_summary("user:alice", since=_t(0), now=w.now),
    }
    assert json.dumps(before, ensure_ascii=False, sort_keys=True) == json.dumps(
        after, ensure_ascii=False, sort_keys=True
    )
