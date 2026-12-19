"""Passive public listings must never launch a room-wide distribution."""

from uuid import uuid4

import pytest

from news_time_support import t, timed_news_room  # noqa: F401
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services.news import NewsService
from ifrontier.services.news_evidence_news import resolve_news_variant
from ifrontier.services.news_access import can_read_variant
from ifrontier.services.user_capabilities import UserCapabilityFacade
from ifrontier.infra.sqlite import news as news_db


def _publish(h, variant, *, admin=False, key="listing", correlation=None):
    return h.env.request(
        "POST", "/news/broadcast", room=h.room, actor="host", admin=admin,
        headers={"Idempotency-Key": key},
        json={"variant_id": variant, "actor_id": "host", "channel": "GLOBAL_MANDATORY",
              "limit_users": 5000, "correlation_id": correlation},
        expect=200,
    ).json()


@pytest.mark.parametrize("admin_first", [True, False])
def test_publication_and_operator_replays_are_separate(timed_news_room, admin_first):
    h = timed_news_room("listing", presence=False, players={"host": 100000., "alice": 200000.}, clock=t(60))
    _, variant = h.create_material(actor="host", at=t(60), symbol="BLUEGOLD", text="BLUEGOLD 兑付暂停")
    corr = str(uuid4())
    if admin_first:
        pushed = _publish(h, variant, admin=True, correlation=corr)
        assert pushed["delivered"] > 0
    def snapshot():
        return (h.query("SELECT delivery_id FROM news_deliveries WHERE variant_id=? ORDER BY delivery_id", (variant,)),
                len(h.reaction_tasks(variant_id=variant)))
    before = snapshot()
    listed = _publish(h, variant, correlation=corr)
    assert listed["delivered"] == 0
    assert _publish(h, variant, correlation=corr) == listed
    assert _publish(h, variant, key="other") == listed
    assert snapshot() == before
    feed = h.env.request("GET", "/news/public/feed", room=h.room, actor="alice", expect=200).json()
    assert [r["variant_id"] for r in feed["items"]].count(variant) == 1
    with h.env.room_scope(h.room):
        assert can_read_variant("user:alice", news_db.get_variant(variant))
        if not admin_first:
            evidence = resolve_news_variant("user:alice", variant_id=variant)
            assert evidence["permission_basis"] == ["PUBLIC_LISTING"]
            assert evidence["snapshot"]["public_broadcasts"] == []
            assert evidence["delivered_at"] is None
    if not admin_first:
        h.tick_at(t(120))
        assert snapshot() == ([], 0)
        assert not h.bot_orders()
        pushed = _publish(h, variant, admin=True, correlation=corr)
        assert pushed["delivered"] > 0
    assert snapshot()[1] > 0
    assert _publish(h, variant, admin=True, correlation=corr) == pushed
    assert _publish(h, variant, correlation=corr) == listed


def test_agent_cannot_push_or_publish_a_private_receipt(timed_news_room):
    h = timed_news_room("agent-list", presence=False, players={"host": 100000., "alice": 200000.}, clock=t(60))
    _, variant = h.create_material(actor="host", at=t(60), symbol="BLUEGOLD", text="BLUEGOLD 兑付暂停")
    h.deliver(variant, "alice", at=t(60), from_actor="host", reason="PRIVATE_SHARE")
    with h.env.room_scope(h.room):
        service = NewsService(SqliteEventStore())
        def publish(user):
            facade = UserCapabilityFacade(user, None, None, None, news_service=service)
            return facade.broadcast_news(variant_id=variant, channel="GLOBAL_MANDATORY")
        with pytest.raises(ValueError, match="public disclosure"):
            publish("alice")
        result = publish("host")
        assert result["delivered"] == 0
        assert publish("host") == result
    h.tick_at(t(130))
    assert not h.reaction_tasks(variant_id=variant)
    assert len(h.query("SELECT * FROM news_deliveries WHERE variant_id=?", (variant,))) == 1


@pytest.mark.parametrize("blocked", [False, True])
def test_listing_does_not_preempt_paid_first_delivery_or_suppression(timed_news_room, blocked):
    """An ordinary player can find the listed variant and buy exact-version suppression."""
    h = timed_news_room("list-paid", presence=False, players={"host": 100000., "alice": 200000.}, clock=t(60))
    _, variant = h.create_material(actor="host", at=t(60), symbol="BLUEGOLD", text="BLUEGOLD 暂停兑付")
    assert _publish(h, variant)["delivered"] == 0
    if blocked:
        h.env.request("POST", "/news/economy/suppressions", room=h.room, actor="alice",
                      headers={"Idempotency-Key": "block-listed"},
                      json={"target_variant_id": variant, "scope": "VERSION",
                            "budget_cash": 100., "ttl_seconds": 120}, expect=200)
    h.env.request("POST", "/news/economy/promotions", room=h.room, actor="host",
                  headers={"Idempotency-Key": "promote-listed"},
                  json={"variant_id": variant, "recipient_ids": ["bot:ret:1"]}, expect=200)
    assert not h.reaction_tasks(variant_id=variant)
    h.set_clock(t(75))
    h.tick_at(t(75))
    assert len(h.reaction_tasks(variant_id=variant)) == (0 if blocked else 1)
    assert [r["delivery_reason"] for r in h.query(
        "SELECT delivery_reason FROM news_deliveries WHERE variant_id=?", (variant,)
    )] == ([] if blocked else ["PAID_PROMOTION"])
