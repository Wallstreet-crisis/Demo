"""Single source of truth for who may read a specific news version.

Design 22's issuance model separates *version* identity from the card wrapper.
The original card owner / issuer may read the root version, but card ownership
alone must not open arbitrary private derived versions.  A concrete version is
readable when the actor:

* is a trusted system author (``system`` / ``author`` / ``gm:*``),
* authored that exact version,
* received that exact version privately (any non-BROADCAST delivery),
* that exact version has been publicly broadcast, or
* for the **root** version only: currently owns the card or is its publisher.

The mutation helpers in ``news_mutation_core`` and the evidence resolver both
delegate here so there is exactly one read rule.  This module only reads; it
never creates tables or events.
"""
from __future__ import annotations

import os
import sqlite3
from typing import Any, Mapping, Sequence

from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services.news_evidence_primitives import (
    identities_match,
    identity_variants,
    is_public_observer,
    normalize_identity,
)

__all__ = [
    "BROADCAST_EVENT_TYPES",
    "FORMAL_SOURCE_TAGS",
    "MARKET_DISCLOSE_REQUIRES_RIGHT_ENV",
    "is_formal_source_tag",
    "TRUSTED_SYSTEM_ACTORS",
    "is_trusted_system_actor",
    "market_disclose_requires_right",
    "variant_is_root",
    "card_owner_row",
    "private_deliveries_for",
    "broadcast_rows_for",
    "news_access_basis",
    "market_original_disclosure_right",
    "can_read_variant",
    "can_publicly_disclose_variant",
]

BROADCAST_EVENT_TYPES = ("news.broadcasted", "EventType.NEWS_BROADCASTED")
TRUSTED_SYSTEM_ACTORS = frozenset({"system", "author", "gm"})
FORMAL_SOURCE_TAGS = frozenset({"company_disclosure", "world_fact"})
#: Toggle for the not-yet-final product rule on market/inventory originals.
#: ``1`` (default, strict): the exact original delivered by a holding may only
#: be publicly disclosed by its current holder when the holding carries an
#: effective ``disclose`` right (buyer-as-author does not bypass it).
#: ``0`` (legacy control): the ordinary author/owner/publisher speech rule
#: applies, which lets a buyer who authored the delivered variant broadcast it.
MARKET_DISCLOSE_REQUIRES_RIGHT_ENV = "IF_NEWS_MARKET_DISCLOSE_REQUIRES_RIGHT"


def market_disclose_requires_right() -> bool:
    """Whether a market/inventory original needs the holding's disclose right."""
    raw = str(os.getenv(MARKET_DISCLOSE_REQUIRES_RIGHT_ENV) or "").strip().lower()
    if not raw:
        return True
    return raw not in {"0", "false", "no", "off"}


def is_formal_source_tag(tag: object) -> bool:
    text = str(tag or "").strip()
    if text in FORMAL_SOURCE_TAGS:
        return True
    return text.startswith("company_disclosure:") or text.startswith("world_fact:")


def is_trusted_system_actor(actor: object) -> bool:
    """Trusted internal author, never claimable by a player session token."""
    norm = normalize_identity(actor)
    # Deliberately do NOT alias-expand here: ``gm`` is the same player-session
    # alias as ``user:gm`` in ``auth.identity_variants``, but the trusted
    # service identity is the exact reserved token ``gm`` (never claimable).
    if norm in TRUSTED_SYSTEM_ACTORS:
        return True
    return norm.startswith("gm:")


def variant_is_root(variant: Mapping[str, Any] | None) -> bool:
    if not variant:
        return False
    return not str(variant.get("parent_variant_id") or "").strip()


def _ids(actor: object) -> list[str]:
    return sorted(identity_variants(actor))


def card_owner_row(card_id: str, actor: object) -> dict[str, Any] | None:
    """The current ownership row of ``card_id`` for ``actor`` (root-only use)."""
    ids = _ids(actor)
    card = str(card_id or "").strip()
    if not ids or not card:
        return None
    marks = ",".join("?" for _ in ids)
    try:
        row = get_connection().execute(
            f"SELECT card_id, user_id, granted_at, granter_id FROM news_ownership "
            f"WHERE card_id = ? AND user_id IN ({marks}) LIMIT 1",
            (card, *ids),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return dict(row) if row is not None else None


def private_deliveries_for(variant_id: str, actor: object) -> list[dict[str, Any]]:
    """Non-BROADCAST deliveries of one exact version to the actor.

    A broadcast receipt is public distribution, not a private holding; it is
    deliberately excluded so ``hold``/``INBOX`` come only from private sends.
    """
    ids = _ids(actor)
    vid = str(variant_id or "").strip()
    if not ids or not vid:
        return []
    marks = ",".join("?" for _ in ids)
    try:
        rows = get_connection().execute(
            f"SELECT delivery_id, card_id, variant_id, to_player_id, from_actor_id, "
            f"visibility_level, delivery_reason, delivered_at, is_read "
            f"FROM news_deliveries WHERE variant_id = ? AND to_player_id IN ({marks}) "
            f"ORDER BY delivered_at ASC, delivery_id ASC",
            (vid, *ids),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    out = []
    for row in rows:
        item = dict(row)
        if str(item.get("delivery_reason") or "").upper() == "BROADCAST":
            continue
        out.append(item)
    return out


def broadcast_rows_for(variant_id: str) -> list[dict[str, Any]]:
    # Disclosure visibility only. Reader history and bot triggers require actual exposure.
    aliases = (*BROADCAST_EVENT_TYPES, "news.listed")
    try:
        rows = get_connection().execute(
            f"SELECT event_id, event_type, occurred_at, payload_json FROM events WHERE event_type IN "
            f"({','.join('?' for _ in aliases)}) "
            f"AND json_extract(payload_json, '$.variant_id') = ? "
            f"ORDER BY occurred_at ASC, event_id ASC",
            (*aliases, str(variant_id or "")),
        ).fetchall()
    except (sqlite3.OperationalError, sqlite3.DatabaseError):
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        payload: dict[str, Any] = {}
        raw = row["payload_json"]
        if isinstance(raw, str):
            try:
                import json

                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    payload = parsed
            except (TypeError, ValueError):
                payload = {}
        out.append(
            {
                "event_id": str(row["event_id"] or ""),
                "listing": row["event_type"] == "news.listed",
                "channel": str(payload.get("channel") or ""),
                "broadcasted_at": str(row["occurred_at"] or ""),
                "delivered_count": int(payload.get("delivered_count") or 0),
            }
        )
    return out


def _compute_basis(
    actor: object,
    *,
    variant: Mapping[str, Any],
    card: Mapping[str, Any] | None,
    ownership_row: Mapping[str, Any] | None,
    deliveries: Sequence[Mapping[str, Any]],
    broadcasts: Sequence[Mapping[str, Any]],
    delivery_id: str | None = None,
) -> dict[str, Any]:
    public_observer = is_public_observer(actor)
    private_deliveries = [
        dict(d)
        for d in deliveries
        if str(d.get("delivery_reason") or "").upper() != "BROADCAST"
    ]
    if delivery_id is not None:
        private_deliveries = [
            d for d in private_deliveries if str(d.get("delivery_id") or "") == str(delivery_id)
        ]
    public_basis = []
    if any(not b.get("listing") for b in broadcasts):
        public_basis.append("PUBLIC_BROADCAST")
    if any(b.get("listing") for b in broadcasts):
        public_basis.append("PUBLIC_LISTING")
    if public_observer:
        return {
            "basis": public_basis,
            "owned": False,
            "ownership": None,
            "delivered": [],
            "authored": False,
            "publisher": False,
            "public": bool(broadcasts),
            "public_observer": True,
        }

    root = variant_is_root(variant)
    owned_row = ownership_row if root and ownership_row is not None else None
    bases: list[str] = []
    if owned_row is not None:
        bases.append("OWNERSHIP")
    if private_deliveries:
        bases.append("INBOX")
        if any(
            str(d.get("delivery_reason") or "").upper() == "PURCHASED"
            for d in private_deliveries
        ):
            bases.append("PURCHASED")
    authored = identities_match(actor, variant.get("author_id"))
    if authored:
        bases.append("AUTHOR")
    publisher = bool(
        root and card is not None and identities_match(actor, card.get("publisher_id"))
    )
    if publisher:
        bases.append("PUBLISHER")
    bases.extend(public_basis)
    return {
        "basis": bases,
        "owned": owned_row is not None,
        "ownership": owned_row,
        "delivered": private_deliveries,
        "authored": authored,
        "publisher": publisher,
        "public": bool(broadcasts),
        "public_observer": False,
    }


def news_access_basis(
    actor: object,
    *,
    variant: Mapping[str, Any],
    card: Mapping[str, Any] | None = None,
    card_id: str | None = None,
    deliveries: Sequence[Mapping[str, Any]] | None = None,
    broadcasts: Sequence[Mapping[str, Any]] | None = None,
    delivery_id: str | None = None,
) -> dict[str, Any]:
    """Resolve the access basis for one exact version.

    Callers that already fetched deliveries/broadcasts may pass them; this
    function fetches only what is missing.  Ownership is consulted for the
    root version only.
    """
    cid = str(card_id or variant.get("card_id") or "")
    root = variant_is_root(variant)
    ownership = card_owner_row(cid, actor) if root else None
    if deliveries is None:
        deliveries = private_deliveries_for(str(variant.get("variant_id") or ""), actor)
    if broadcasts is None:
        broadcasts = broadcast_rows_for(str(variant.get("variant_id") or ""))
    return _compute_basis(
        actor,
        variant=variant,
        card=card,
        ownership_row=ownership,
        deliveries=deliveries,
        broadcasts=broadcasts,
        delivery_id=delivery_id,
    )


def _inventory_rows_for_variant(card_id: str, variant_id: str) -> list[dict[str, Any]]:
    if not card_id or not variant_id:
        return []
    try:
        rows = get_connection().execute(
            "SELECT * FROM news_inventory_instances WHERE card_id = ? AND variant_id = ?",
            (str(card_id), str(variant_id)),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(row) for row in rows]


def _root_variant_row(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """Walk parent links to the root of the same-source version chain."""
    if variant_is_root(row):
        return dict(row)
    seen: set[str] = set()
    cursor: Mapping[str, Any] | None = row
    for _ in range(128):
        parent_id = str((cursor or {}).get("parent_variant_id") or "").strip()
        if not parent_id:
            return dict(cursor) if cursor is not None else None
        if parent_id in seen:
            return None
        seen.add(parent_id)
        try:
            fetched = get_connection().execute(
                "SELECT * FROM news WHERE variant_id = ? LIMIT 1", (parent_id,)
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        if fetched is None:
            return None
        cursor = dict(fetched)
    return None


def market_original_disclosure_right(
    actor: object,
    row: Mapping[str, Any] | None,
    *,
    root_row: Mapping[str, Any] | None = None,
) -> bool | None:
    """Public-disclosure rule for a market/inventory original and its descendants.

    Returns ``None`` when the version is not part of a market/inventory-backed
    source (an ordinary card, or its fresh-card retelling), so the normal
    author/owner/publisher rule applies.  For the exact inventory-delivered
    original *and* same-source rewrites on that card, the not-yet-final product
    rule (``IF_NEWS_MARKET_DISCLOSE_REQUIRES_RIGHT``, default strict) applies:

    * trusted system actors may always publish;
    * an exact version that is already public stays publishable;
    * otherwise the actor must currently hold the inventory instance and its
      effective rights must include ``disclose``.  The buyer being the author
      of the delivered original, or a former holder after resale, does not
      bypass the restriction.

    Once the root of the source is already publicly broadcast, a private
    descendant is no longer treated as restricted here: it falls through to
    the ordinary author/owner/publisher rule (an author may publish their own
    rewrite; an unrelated private recipient still may not leak it).

    Fresh independent cards are outside the market source and remain a valid
    personal retelling route.
    """
    if not row or not market_disclose_requires_right():
        return None
    root = root_row if root_row is not None else _root_variant_row(row)
    if not root:
        return None
    card_id = str(root.get("card_id") or row.get("card_id") or "")
    root_id = str(root.get("variant_id") or "")
    variant_id = str(row.get("variant_id") or "")
    instances = _inventory_rows_for_variant(card_id, root_id)
    if not instances:
        return None
    if is_trusted_system_actor(actor):
        return True
    if variant_id and broadcast_rows_for(variant_id):
        return True
    if variant_id != root_id and broadcast_rows_for(root_id):
        # The source itself is public: descendants follow the ordinary rule.
        return None
    from ifrontier.services.news_market_common import effective_rights

    for instance in instances:
        if not identities_match(actor, instance.get("owner_id")):
            continue
        if bool(effective_rights(instance).get("disclose")):
            return True
    return False


def _has_any_ownership(card_id: str, actor: object) -> bool:
    return card_owner_row(card_id, actor) is not None


def can_read_variant(actor: object, row: Mapping[str, Any] | None) -> bool:
    """Whether ``actor`` may lawfully read this specific version.

    This is the single predicate shared by mutation/views/patch inspection.
    Evidence resolution uses :func:`news_access_basis` for the same rule plus
    the basis labels.
    """
    if not row or not row.get("variant_id"):
        return False
    if is_trusted_system_actor(actor):
        return True
    variant_id = str(row.get("variant_id"))
    if identities_match(actor, row.get("author_id")):
        return True
    card_id = str(row.get("card_id") or "")
    if private_deliveries_for(variant_id, actor):
        return True
    if broadcast_rows_for(variant_id):
        return True
    if variant_is_root(row) and card_id:
        if _has_any_ownership(card_id, actor):
            return True
        card = _card_row(card_id)
        if card is not None and identities_match(actor, card.get("publisher_id")):
            return True
    return False


def can_publicly_disclose_variant(actor: object, row: Mapping[str, Any] | None) -> bool:
    """Read + public disclosure right for one exact version.

    Public disclosure is an originator/owner right (or a version that is
    already public); a private recipient may forward privately but may not
    turn someone else's private material into a global broadcast.

    Market/inventory originals are special: the exact delivered version and
    same-source rewrites on that card are governed by the holding disclosure
    right under the configurable product rule (see
    :func:`market_original_disclosure_right`).  A fresh independent card is not
    part of that source and remains a normal retelling.
    """
    if not row or not row.get("variant_id"):
        return False
    if is_trusted_system_actor(actor):
        return True
    if not can_read_variant(actor, row):
        return False
    market_right = market_original_disclosure_right(actor, row)
    if market_right is not None:
        return market_right
    variant_id = str(row.get("variant_id"))
    if identities_match(actor, row.get("author_id")):
        return True
    if broadcast_rows_for(variant_id):
        return True
    if variant_is_root(row):
        card_id = str(row.get("card_id") or "")
        if card_id and _has_any_ownership(card_id, actor):
            return True
        card = _card_row(card_id) if card_id else None
        if card is not None and identities_match(actor, card.get("publisher_id")):
            return True
    return False


def _card_row(card_id: str) -> dict[str, Any] | None:
    try:
        row = get_connection().execute(
            "SELECT * FROM news WHERE card_id = ? AND variant_id IS NULL LIMIT 1",
            (str(card_id),),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return dict(row) if row is not None else None
