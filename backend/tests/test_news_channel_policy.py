"""Pure channel-policy contract tests (design 28 / M1)."""
from __future__ import annotations

from news_market_test_support import market_env, news_db  # noqa: F401

from ifrontier.services.news_channel_policy import (
    EXPOSURE_BUSINESS,
    EXPOSURE_NATURAL,
    EXPOSURE_PAID,
    EXPOSURE_STRANGER,
    EXPOSURE_SUBSCRIBED,
    EXPOSURE_SYSTEM,
    TIER_ACTIVE,
    TIER_CANDIDATE,
    TIER_NONE,
    TIER_URGENT,
    classify_delivery,
    natural_seed_allowed,
    receiver_subscription,
    suppression_applicable_for_reason,
)


def test_private_forward_is_candidate_for_stranger_but_active_for_subscriber(market_env):
    news_db.create_user("user:alice")
    news_db.create_user("bot:ret:1")
    news_db.create_user("bot:ret:2")
    # bot:ret:1 follows alice; bot:ret:2 does not.
    news_db.follow("bot:ret:1", "user:alice")
    stranger = classify_delivery(
        delivery_reason="MANUAL_FORWARD",
        from_actor="user:alice",
        to_player="bot:ret:2",
    )
    assert stranger.tier == TIER_CANDIDATE
    assert stranger.exposure_kind == EXPOSURE_STRANGER
    assert stranger.auto_reaction is False
    assert stranger.reading_candidate is True
    assert stranger.natural_seed is False
    assert stranger.suppression_applicable is False
    assert natural_seed_allowed(stranger) is False
    assert natural_seed_allowed(stranger, first_read=True) is True

    subscriber = classify_delivery(
        delivery_reason="MANUAL_FORWARD",
        from_actor="user:alice",
        to_player="bot:ret:1",
    )
    assert subscriber.tier == TIER_ACTIVE
    assert subscriber.exposure_kind == EXPOSURE_SUBSCRIBED
    assert subscriber.auto_reaction is True
    assert subscriber.relationship == "follows_sender"
    assert subscriber.suppression_applicable is False
    assert receiver_subscription("bot:ret:1", "user:alice") == "follows_sender"
    assert receiver_subscription("bot:ret:2", "user:alice") is None


def test_paid_natural_system_and_business_tiers(market_env):
    paid = classify_delivery(
        delivery_reason="PAID_PROMOTION", from_actor="user:host", to_player="bot:ret:1"
    )
    assert (paid.tier, paid.exposure_kind, paid.auto_reaction, paid.natural_seed) == (
        TIER_ACTIVE,
        EXPOSURE_PAID,
        True,
        True,
    )
    assert paid.suppression_applicable is True
    natural = classify_delivery(
        delivery_reason="NATURAL_FORWARD", from_actor="bot:ret:1", to_player="bot:ret:2"
    )
    assert natural.tier == TIER_ACTIVE and natural.exposure_kind == EXPOSURE_NATURAL
    assert natural.suppression_applicable is True
    system = classify_delivery(
        delivery_reason="SYSTEM_SPAWN", from_actor="system", to_player="bot:ret:1"
    )
    assert system.tier == TIER_URGENT and system.exposure_kind == EXPOSURE_SYSTEM
    assert system.auto_reaction is True and system.natural_seed is True
    broadcast = classify_delivery(
        delivery_reason="BROADCAST", from_actor="system", to_player="bot:ret:1"
    )
    assert broadcast.tier == TIER_URGENT and broadcast.suppression_applicable is False
    business = classify_delivery(
        delivery_reason="PURCHASED", from_actor="system", to_player="bot:ret:1"
    )
    assert business.tier == TIER_ACTIVE and business.exposure_kind == EXPOSURE_BUSINESS
    assert business.auto_reaction is True
    # Business/black-market delivery is an eligible source; privacy/restricted
    # tags still block automatic spread in natural_material_block.
    assert business.natural_seed is True
    assert business.suppression_applicable is False


def test_public_listing_and_unknown_fail_closed(market_env):
    listed = classify_delivery(
        delivery_reason="PUBLIC_LISTING", from_actor="user:alice", to_player="bot:ret:1"
    )
    assert listed.tier == TIER_NONE
    assert listed.auto_reaction is False and listed.reading_candidate is False
    assert listed.natural_seed is False
    unknown = classify_delivery(
        delivery_reason="CLIENT_INVENTED_PUSH", from_actor="user:alice", to_player="bot:ret:1"
    )
    assert unknown.tier == TIER_CANDIDATE
    assert unknown.auto_reaction is False
    assert unknown.natural_seed is False
    assert unknown.suppression_applicable is False
    assert natural_seed_allowed(unknown, first_read=True) is False


def test_suppression_applicability_by_channel(market_env):
    assert suppression_applicable_for_reason("PAID_PROMOTION") is True
    assert suppression_applicable_for_reason("NATURAL_FORWARD") is True
    assert suppression_applicable_for_reason("MANUAL_FORWARD") is False
    assert suppression_applicable_for_reason("SOCIAL_PROPAGATION") is False
    assert suppression_applicable_for_reason("PURCHASED") is False
    assert suppression_applicable_for_reason("BROADCAST") is False
