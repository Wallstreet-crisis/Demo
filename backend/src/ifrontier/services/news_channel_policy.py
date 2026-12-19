"""Unified receiver-attention policy for news deliveries (design 28 / M1).

This module is the single read-only place that decides, for an actual delivery,
what kind of exposure it is and how the recipient's attention/market reaction
should treat it.  It never reads hidden world truth and never grants a write;
delivery/queue code remains responsible for idempotency and transactions.

Tiers
-----
``URGENT``
    System/operator broadcasts, scenario grants and other strictly authorized
    system transactions.  Preserved as active exposure.
``ACTIVE``
    Paid promotion, natural forwarding from an eligible source, follower
    propagation, and private sharing to a recipient who has an established
    relationship with the sender (follows the sender or is a contract
    counterparty).  These may schedule the normal delayed judgment.
``CANDIDATE``
    Unsolicited private sharing (``/news/forward`` from a stranger).  It is a
    private submission in the recipient's accessible range; it does **not**
    force an urgent market reaction and does not seed natural propagation
    before the recipient actually reads it.  It competes in the receiver's
    bounded reading cycle.
``NONE``
    Public listings / chat-only / unknown input that cannot enter a formal
    reaction path by itself.

The policy is deliberately fail-closed: an unknown delivery reason is not
treated as urgent/paid.  Client-supplied channel strings and actor ids never
raise a tier; only server-verified delivery reasons and stored relationships
do.
"""
from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, Mapping, Optional

from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services.news_evidence_primitives import (
    identity_variants,
    normalize_identity,
)


TIER_URGENT = "URGENT"
TIER_ACTIVE = "ACTIVE"
TIER_CANDIDATE = "CANDIDATE"
TIER_NONE = "NONE"

EXPOSURE_SYSTEM = "SYSTEM"
EXPOSURE_PAID = "PAID_EXPOSURE"
EXPOSURE_NATURAL = "NATURAL_SOURCE"
EXPOSURE_SUBSCRIBED = "SUBSCRIBED_SHARE"
EXPOSURE_BUSINESS = "BUSINESS_GRANT"
EXPOSURE_STRANGER = "STRANGER_PRIVATE"
EXPOSURE_PUBLIC_LISTING = "PUBLIC_LISTING"
EXPOSURE_UNKNOWN = "UNKNOWN"

_URGENT_REASONS = frozenset({"BROADCAST", "SYSTEM_BROADCAST"})
_URGENT_PREFIXES = ("SYSTEM_", "SCENARIO_")
_PAID_REASONS = frozenset({"PAID_PROMOTION", "PROMOTION_FORWARD"})
_NATURAL_REASONS = frozenset({"NATURAL_FORWARD"})
_SOCIAL_REASONS = frozenset({"SOCIAL_PROPAGATION"})
_BUSINESS_REASONS = frozenset(
    {
        "PURCHASED",
        "MANUAL_ACTIVATION",
        "BROKER_TIP",
        "EXTERNAL_RECEIPT",
        "NPC_QUOTE_RESULT",
        "PERSONAL_REVIEW",
        "PRIVATE_BRIEF",
        "CONTRACT_DELIVERY",
        "BUSINESS_DELIVERY",
    }
)
_BUSINESS_PREFIXES = ("INTELLIGENCE:", "CONTRACT:", "BUSINESS:", "PURCHASE:")
_PUBLIC_ONLY_REASONS = frozenset({"PUBLIC_LISTING", "NEWS_LISTED", "LISTED"})


@dataclass(frozen=True)
class ExposureDecision:
    tier: str
    exposure_kind: str
    auto_reaction: bool
    reading_candidate: bool
    natural_seed: bool
    suppression_applicable: bool
    reason: str
    delivery_reason: str = ""
    relationship: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _norm_any(value: Any) -> str:
    return normalize_identity(value)


def _same_identity(left: Any, right: Any) -> bool:
    return bool(identity_variants(left) & identity_variants(right))


def _contract_counterparties(actor: Any) -> set[str]:
    """Counterparties in stored contracts for ``actor`` (bounded query)."""
    actor_norm = _norm_any(actor)
    if not actor_norm:
        return set()
    variants = sorted(identity_variants(actor))
    like_parts: list[str] = []
    like_params: list[str] = []
    for column in (
        "parties_json",
        "required_signers_json",
        "signed_parties_json",
        "invited_parties_json",
    ):
        for variant in variants:
            like_parts.append(f"{column} LIKE ?")
            like_params.append(f'%"{variant}"%')
    try:
        rows = get_connection().execute(
            "SELECT creator_id, parties_json, required_signers_json, "
            "signed_parties_json, invited_parties_json FROM contracts "
            "WHERE creator_id IN (" + ",".join("?" for _ in variants) + ") "
            "OR " + " OR ".join(like_parts) + " LIMIT 500",
            tuple(variants) + tuple(like_params),
        ).fetchall()
    except sqlite3.OperationalError:
        return set()
    import json

    contacts: set[str] = set()
    for row in rows:
        members: set[str] = set()
        creator = normalize_identity(row["creator_id"])
        if creator:
            members.add(creator)
        for key in (
            "parties_json",
            "required_signers_json",
            "signed_parties_json",
            "invited_parties_json",
        ):
            raw = row[key]
            try:
                parsed = json.loads(raw) if raw else []
            except (TypeError, ValueError):
                parsed = []
            if isinstance(parsed, list):
                members.update(normalize_identity(v) for v in parsed if v)
        if not any(_same_identity(actor_norm, member) for member in members):
            continue
        for member in members:
            if member and not _same_identity(actor_norm, member):
                contacts.add(member)
    return contacts


def receiver_subscription(receiver: Any, sender: Any) -> Optional[str]:
    """Return how strongly ``receiver`` has opted into ``sender``'s material.

    A one-way follow of the receiver *by* the sender, a single chat thread, or
    a one-time intro fee is intentionally not consent.  Only the receiver's own
    follow of the sender or an actual contract relationship counts here.
    """
    receiver_norm = _norm_any(receiver)
    sender_norm = _norm_any(sender)
    if not receiver_norm or not sender_norm or _same_identity(receiver_norm, sender_norm):
        return None
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT follower_id, followee_id FROM news_follows "
            "WHERE follower_id IN (" + ",".join("?" for _ in identity_variants(receiver)) + ") "
            "LIMIT 500",
            tuple(sorted(identity_variants(receiver))),
        ).fetchall()
        if any(_same_identity(row["followee_id"], sender_norm) for row in rows):
            return "follows_sender"
    except sqlite3.OperationalError:
        pass
    if sender_norm in _contract_counterparties(receiver_norm):
        return "contract_counterparty"
    return None


def _decision(
    *,
    tier: str,
    exposure_kind: str,
    auto_reaction: bool,
    reading_candidate: bool,
    natural_seed: bool,
    suppression_applicable: bool,
    reason: str,
    delivery_reason: str,
    relationship: Optional[str] = None,
) -> ExposureDecision:
    return ExposureDecision(
        tier=tier,
        exposure_kind=exposure_kind,
        auto_reaction=auto_reaction,
        reading_candidate=reading_candidate,
        natural_seed=natural_seed,
        suppression_applicable=suppression_applicable,
        reason=reason,
        delivery_reason=str(delivery_reason or ""),
        relationship=relationship,
    )


def classify_delivery(
    *,
    delivery_reason: Any,
    from_actor: Any,
    to_player: Any,
    variant_id: Optional[str] = None,
    channel: Any = "",
    visibility_level: Any = "NORMAL",
    now: Any = None,
) -> ExposureDecision:
    """Classify one actual delivery (pure read apart from bounded relationship SQL).

    ``now`` is accepted for callers/future time-aware rules; the initial rules
    are time-independent so a classification cannot leak timing/truth.
    """
    del variant_id, channel, visibility_level, now  # not used for truth/priority
    reason_raw = str(delivery_reason or "").strip()
    reason = reason_raw.upper()
    sender = _norm_any(from_actor)
    receiver = _norm_any(to_player)

    if reason in _PUBLIC_ONLY_REASONS:
        return _decision(
            tier=TIER_NONE,
            exposure_kind=EXPOSURE_PUBLIC_LISTING,
            auto_reaction=False,
            reading_candidate=False,
            natural_seed=False,
            suppression_applicable=False,
            reason="PUBLIC_LISTING_NOT_DELIVERY",
            delivery_reason=reason_raw,
        )
    if reason in _URGENT_REASONS or reason.startswith(_URGENT_PREFIXES):
        return _decision(
            tier=TIER_URGENT,
            exposure_kind=EXPOSURE_SYSTEM,
            auto_reaction=True,
            reading_candidate=False,
            natural_seed=True,
            suppression_applicable=False,
            reason="SYSTEM_OR_OPERATOR_EXPOSURE",
            delivery_reason=reason_raw,
        )
    if reason in _PAID_REASONS:
        return _decision(
            tier=TIER_ACTIVE,
            exposure_kind=EXPOSURE_PAID,
            auto_reaction=True,
            reading_candidate=False,
            natural_seed=True,
            suppression_applicable=True,
            reason="PAID_EXPOSURE",
            delivery_reason=reason_raw,
        )
    if reason in _NATURAL_REASONS:
        return _decision(
            tier=TIER_ACTIVE,
            exposure_kind=EXPOSURE_NATURAL,
            auto_reaction=True,
            reading_candidate=False,
            natural_seed=True,
            suppression_applicable=True,
            reason="ELIGIBLE_NATURAL_SOURCE",
            delivery_reason=reason_raw,
        )
    if reason in _SOCIAL_REASONS:
        return _decision(
            tier=TIER_ACTIVE,
            exposure_kind=EXPOSURE_SUBSCRIBED,
            auto_reaction=True,
            reading_candidate=False,
            natural_seed=True,
            suppression_applicable=False,
            reason="FOLLOWER_PROPAGATION_LEGACY",
            delivery_reason=reason_raw,
        )
    if reason in _BUSINESS_REASONS or reason.startswith(_BUSINESS_PREFIXES):
        return _decision(
            tier=TIER_ACTIVE,
            exposure_kind=EXPOSURE_BUSINESS,
            auto_reaction=True,
            reading_candidate=False,
            # A legitimately granted business/black-market delivery is an
            # eligible source (privacy/restricted material still blocks auto
            # spread inside natural_material_block); it is still not treated
            # as paid promotion/suppression channel.
            natural_seed=True,
            suppression_applicable=False,
            reason="BUSINESS_AUTHORIZED_DELIVERY",
            delivery_reason=reason_raw,
        )
    if reason == "MANUAL_FORWARD":
        relation = receiver_subscription(receiver, sender)
        if relation:
            return _decision(
                tier=TIER_ACTIVE,
                exposure_kind=EXPOSURE_SUBSCRIBED,
                auto_reaction=True,
                reading_candidate=False,
                natural_seed=True,
                suppression_applicable=False,
                reason=f"MANUAL_FORWARD_{relation.upper()}",
                delivery_reason=reason_raw,
                relationship=relation,
            )
        return _decision(
            tier=TIER_CANDIDATE,
            exposure_kind=EXPOSURE_STRANGER,
            auto_reaction=False,
            reading_candidate=True,
            natural_seed=False,
            suppression_applicable=False,
            reason="STRANGER_PRIVATE_SUBMISSION",
            delivery_reason=reason_raw,
            relationship=None,
        )
    # Unknown/unsupported delivery reasons are deliberately not urgent and
    # never natural seeds.  Existing recipients may still read them through
    # the bounded reading cycle.
    return _decision(
        tier=TIER_CANDIDATE,
        exposure_kind=EXPOSURE_UNKNOWN,
        auto_reaction=False,
        reading_candidate=True,
        natural_seed=False,
        suppression_applicable=False,
        reason="UNKNOWN_REASON_CANDIDATE_ONLY",
        delivery_reason=reason_raw,
    )


def natural_seed_allowed(
    decision: ExposureDecision, *, first_read: bool = False
) -> bool:
    """Whether this exposure may open a natural-propagation opportunity.

    Stranger private submissions may become natural seeds only after the
    recipient actually read them (``first_read``); unknown reasons never seed.
    """
    if decision.natural_seed:
        return True
    if decision.exposure_kind == EXPOSURE_STRANGER and first_read:
        return True
    return False


def suppression_applicable_for_reason(reason: Any) -> bool:
    """Channel-level suppression applicability (private chat/manual/business are
    not suppressible; paid exposure and natural forwarding are)."""
    normalized = str(reason or "").strip().upper()
    decision = classify_delivery(
        delivery_reason=normalized, from_actor="", to_player=""
    )
    return bool(decision.suppression_applicable)


__all__ = [
    "EXPOSURE_BUSINESS",
    "EXPOSURE_NATURAL",
    "EXPOSURE_PAID",
    "EXPOSURE_PUBLIC_LISTING",
    "EXPOSURE_STRANGER",
    "EXPOSURE_SUBSCRIBED",
    "EXPOSURE_SYSTEM",
    "EXPOSURE_UNKNOWN",
    "ExposureDecision",
    "TIER_ACTIVE",
    "TIER_CANDIDATE",
    "TIER_NONE",
    "TIER_URGENT",
    "classify_delivery",
    "natural_seed_allowed",
    "receiver_subscription",
    "suppression_applicable_for_reason",
]
