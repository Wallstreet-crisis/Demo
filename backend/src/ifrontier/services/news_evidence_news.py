"""News-variant evidence resolution (access bases, version chain, group root).

A specific version is referenceable when the actor lawfully holds or may read
it: public broadcast, non-BROADCAST inbox delivery, current card ownership,
variant authorship or card publishing.  Retellings and corrections share the
root card's source group; ``_news_descendants`` reports later versions without
ever replacing the referenced one.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite import news_issuance as issuance_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services.account_authority import account_readable_by
from ifrontier.services.explanations.access import (
    EvidenceAccess,
    contract_readable_by,
    redact_condition_evidence,
    redact_rule_executed_payload,
    redact_transfer_evidence,
)
from ifrontier.services.game_time import economic_now, parse_time_utc
from ifrontier.services.news_access import (
    can_read_variant as _can_read_variant,
    is_formal_source_tag,
    market_original_disclosure_right,
    news_access_basis,
    variant_is_root,
)

from ifrontier.services.news_evidence_primitives import *  # noqa: F401,F403

__all__ = [
    "_variant_row",
    "_card_row",
    "_delivery_rows",
    "_delivery_times",
    "_ownership_row",
    "_ownership_times",
    "_broadcasts_for_variant",
    "_mutation_event",
    "_variant_chain",
    "_root_card",
    "_variant_relation",
    "_news_version_core",
    "_source_class",
    "_news_access",
    "_has_any_news_relation",
    "_card_owner_any",
    "resolve_news_variant",
    "_news_descendants",
]


def _variant_row(variant_id: str) -> dict[str, Any] | None:
    return _fetchone("SELECT * FROM news WHERE variant_id = ? LIMIT 1", (variant_id,))


def _card_row(card_id: str) -> dict[str, Any] | None:
    return _fetchone(
        "SELECT * FROM news WHERE card_id = ? AND variant_id IS NULL LIMIT 1", (card_id,)
    )


def _delivery_rows(variant_id: str, actor: object) -> list[dict[str, Any]]:
    ids = sorted(identity_variants(actor))
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    return _fetchall(
        f"SELECT delivery_id, card_id, variant_id, to_player_id, from_actor_id, "
        f"visibility_level, delivery_reason, delivered_at, is_read "
        f"FROM news_deliveries WHERE variant_id = ? AND to_player_id IN ({marks})",
        (variant_id, *ids),
    )


def _delivery_times(variant_id: str, delivery_rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Authoritative delivery time: the ``news.delivered`` event if persisted."""
    out: dict[str, str] = {}
    if not delivery_rows:
        return out
    ids = [str(d.get("delivery_id") or "") for d in delivery_rows]
    marks = ",".join("?" for _ in ids)
    aliases = _event_aliases("news.delivered")
    rows = _fetchall(
        f"SELECT occurred_at, payload_json FROM events WHERE event_type IN ({','.join('?' for _ in aliases)}) "
        f"AND json_extract(payload_json, '$.delivery_id') IN ({marks})",
        (*aliases, *ids),
    )
    for row in rows:
        payload = _json_obj(row.get("payload_json"))
        did = str(payload.get("delivery_id") or "")
        at = iso(row.get("occurred_at"))
        if did and at and (did not in out or at < out[did]):
            out[did] = at
    return out


def _ownership_row(card_id: str, actor: object) -> dict[str, Any] | None:
    ids = sorted(identity_variants(actor))
    if not ids:
        return None
    marks = ",".join("?" for _ in ids)
    return _fetchone(
        f"SELECT card_id, user_id, granted_at, granter_id FROM news_ownership "
        f"WHERE card_id = ? AND user_id IN ({marks}) LIMIT 1",
        (card_id, *ids),
    )


def _ownership_times(card_id: str) -> list[dict[str, Any]]:
    aliases = _event_aliases("news.ownership_granted") + _event_aliases("news.ownership_transferred")
    rows = _fetchall(
        f"SELECT occurred_at, event_type, payload_json FROM events WHERE event_type IN "
        f"({','.join('?' for _ in aliases)}) AND json_extract(payload_json, '$.card_id') = ? "
        f"ORDER BY occurred_at ASC",
        (*aliases, card_id),
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        payload = _json_obj(row.get("payload_json"))
        out.append(
            {
                "at": iso(row.get("occurred_at")),
                "event_type": str(row.get("event_type") or ""),
                "to_user_id": str(payload.get("to_user_id") or ""),
                "to_user_ids": identity_variants(payload.get("to_user_id")),
                "from_user_id": str(payload.get("from_user_id") or ""),
            }
        )
    return out


def _broadcasts_for_variant(variant_id: str) -> list[dict[str, Any]]:
    aliases = (*_event_aliases("news.broadcasted"), "news.listed")
    rows = _fetchall(
        f"SELECT event_id, event_type, occurred_at, payload_json FROM events WHERE event_type IN "
        f"({','.join('?' for _ in aliases)}) AND json_extract(payload_json, '$.variant_id') = ? "
        f"ORDER BY occurred_at ASC, event_id ASC",
        (*aliases, variant_id),
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        payload = _json_obj(row.get("payload_json"))
        at = iso(row.get("occurred_at"))
        if at is None:
            continue
        out.append(
            {
                "event_id": str(row.get("event_id") or ""),
                "listing": row["event_type"] == "news.listed",
                "channel": str(payload.get("channel") or ""),
                "broadcasted_at": at,
                "delivered_count": int(payload.get("delivered_count") or 0),
            }
        )
    return out


def _mutation_event(variant_id: str) -> dict[str, Any] | None:
    aliases = _event_aliases("news.variant_mutated")
    return _fetchone(
        f"SELECT event_id, occurred_at, payload_json FROM events WHERE event_type IN "
        f"({','.join('?' for _ in aliases)}) AND json_extract(payload_json, '$.new_variant_id') = ? LIMIT 1",
        (*aliases, variant_id),
    )


def _variant_chain(variant: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """Walk ``parent_variant_id`` to the root; returns (chain root->self, missing_parent)."""
    chain: list[dict[str, Any]] = [dict(variant)]
    seen = {str(variant.get("variant_id") or "")}
    cursor = variant
    missing: str | None = None
    for _ in range(_MAX_CHAIN):
        parent_id = str(cursor.get("parent_variant_id") or "").strip()
        if not parent_id:
            break
        if parent_id in seen:
            missing = parent_id
            break
        parent = _variant_row(parent_id)
        if parent is None:
            missing = parent_id
            break
        seen.add(parent_id)
        chain.append(parent)
        cursor = parent
    chain.reverse()
    return chain, missing


def _root_card(card_id: str, card_row: Mapping[str, Any] | None) -> list[str]:
    """Return the card ancestry root->card (parent_card_id chain, cycle-safe)."""
    chain: list[str] = [str(card_id)]
    seen = {str(card_id)}
    cursor = card_row
    for _ in range(_MAX_CHAIN):
        parent_card = str((cursor or {}).get("parent_card_id") or "").strip()
        if not parent_card or parent_card in seen:
            break
        seen.add(parent_card)
        chain.append(parent_card)
        cursor = _card_row(parent_card)
        if cursor is None:
            break
    chain.reverse()
    return chain


def _variant_relation(variant: Mapping[str, Any]) -> str:
    parent = str(variant.get("parent_variant_id") or "").strip()
    if not parent:
        return "original"
    if _mutation_event(str(variant.get("variant_id") or "")) is not None:
        return "correction"
    issuance = issuance_db.get_issuance(str(variant.get("variant_id") or ""))
    if issuance is not None and (
        issuance.get("corrects_variant_id")
        or issuance.get("supersedes_variant_id")
        or "correction" in str(issuance.get("source_type") or "").lower()
    ):
        return "correction"
    return "retelling"


def _news_version_core(
    variant: Mapping[str, Any],
    card: Mapping[str, Any],
    *,
    root_card_id: str,
    root_variant_id: str,
    relation: str,
) -> dict[str, Any]:
    """Stable version fingerprint: excludes viewer-specific delivery/ownership."""
    published = iso(variant.get("published_at") or variant.get("created_at")) or ""
    return {
        "kind": "news_variant",
        "card_id": str(variant.get("card_id") or card.get("card_id") or ""),
        "variant_id": str(variant.get("variant_id") or ""),
        "root_card_id": str(root_card_id or ""),
        "root_variant_id": str(root_variant_id or ""),
        "parent_variant_id": str(variant.get("parent_variant_id") or "") or None,
        "relation": str(relation or "original"),
        "text": str(variant.get("text") or ""),
        "published_at": published,
        "author_id": normalize_identity(variant.get("author_id")),
        "card_kind": str(card.get("kind") or ""),
    }


def _issuance_view(
    variant_id: str, variant: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
    """Public-safe formal issuance credential for one exact version."""
    issuance = issuance_db.get_issuance(str(variant_id or ""))
    if issuance is None:
        return None
    text = None if variant is None else str(variant.get("text") or "")
    digest_matches = (
        None
        if text is None
        else sha256_hex(text) == str(issuance.get("content_digest") or "")
    )
    return {
        "issuance_id": str(issuance.get("issuance_id") or ""),
        "variant_id": str(issuance.get("variant_id") or ""),
        "card_id": str(issuance.get("card_id") or ""),
        "issuer_id": normalize_identity(issuance.get("issuer_id")),
        "issuer_kind": str(issuance.get("issuer_kind") or ""),
        "source_type": str(issuance.get("source_type") or ""),
        "source_ref": str(issuance.get("source_ref") or "") or None,
        "scope": dict(issuance.get("scope") or {}),
        "content_digest": str(issuance.get("content_digest") or ""),
        "content_digest_matches": digest_matches,
        "issued_at": str(issuance.get("issued_at") or ""),
        "supersedes_variant_id": issuance.get("supersedes_variant_id"),
        "corrects_variant_id": issuance.get("corrects_variant_id"),
    }


def _source_class(
    card: Mapping[str, Any],
    broadcasts: Sequence[Mapping[str, Any]],
    *,
    variant_id: str | None = None,
    variant: Mapping[str, Any] | None = None,
) -> str:
    """Authenticity class of *this exact version*, not of its card wrapper.

    Only a version with its own trusted formal issuance row is a
    ``FORMAL_ANNOUNCEMENT``.  A broadcast player rewrite, a copy on a new card
    and a player derivative on an official card are ordinary public reports
    even when the card kind/tags look official.
    """
    if variant_id:
        issuance = issuance_db.get_issuance(str(variant_id))
        if issuance is not None:
            row = variant
            if row is None:
                row = _variant_row(str(variant_id))
            issued_text = "" if row is None else str(row.get("text") or "")
            if row is not None and sha256_hex(issued_text) == str(
                issuance.get("content_digest") or ""
            ):
                return "FORMAL_ANNOUNCEMENT"
    if broadcasts:
        return "PUBLIC_REPORT"
    return "PRIVATE_INTEL"


def _news_access(
    actor: object,
    *,
    variant: Mapping[str, Any],
    card: Mapping[str, Any] | None,
    card_id: str,
    deliveries: Sequence[Mapping[str, Any]],
    broadcasts: Sequence[Mapping[str, Any]],
    delivery_id: str | None = None,
) -> dict[str, Any]:
    """Resolve access bases and acquisition/delivery/disclosure times."""
    access = news_access_basis(
        actor,
        variant=variant,
        card=card,
        card_id=card_id,
        deliveries=deliveries,
        broadcasts=broadcasts,
        delivery_id=delivery_id,
    )
    if access.get("public_observer"):
        access["delivery_event_times"] = {}
        return access
    private_deliveries = list(access.get("delivered") or [])
    access["delivery_event_times"] = _delivery_times(
        str(variant.get("variant_id") or ""), private_deliveries
    )
    return access


def _has_any_news_relation(actor: object, *, variant_id: str | None, card_id: str | None) -> bool:
    """Whether the actor has any legitimate relation (used to reveal version-missing)."""
    if is_public_observer(actor):
        return False
    if card_id and _ownership_row(card_id, actor) is not None:
        return True
    if variant_id:
        if _delivery_rows(variant_id, actor):
            return True
        if card_id is None:
            variant = _variant_row(variant_id)
            if variant is not None and identities_match(actor, variant.get("author_id")):
                return True
    if card_id and _card_owner_any(card_id, actor):
        return True
    return False


def _card_owner_any(card_id: str, actor: object) -> bool:
    return _ownership_row(card_id, actor) is not None


def resolve_news_variant(
    actor: object,
    *,
    variant_id: str | None = None,
    card_id: str | None = None,
    delivery_id: str | None = None,
    now: object | None = None,
) -> dict[str, Any]:
    """Resolve one concrete news version the actor may lawfully hold/read."""
    vid = str(variant_id or "").strip() or None
    cid = str(card_id or "").strip() or None
    did = str(delivery_id or "").strip() or None
    if did:
        delivery = _fetchone(
            "SELECT delivery_id, card_id, variant_id, to_player_id, from_actor_id, delivery_reason, "
            "visibility_level, delivered_at FROM news_deliveries WHERE delivery_id = ? LIMIT 1",
            (did,),
        )
        if delivery is None or not identities_match(actor, delivery.get("to_player_id")):
            raise EvidenceError(STATUS_UNAUTHORIZED, "delivery not accessible")
        delivery_vid = str(delivery.get("variant_id") or "")
        delivery_cid = str(delivery.get("card_id") or "")
        if vid is not None and vid != delivery_vid:
            raise EvidenceError(STATUS_UNAUTHORIZED, "delivery does not match requested version")
        if cid is not None and delivery_cid and cid != delivery_cid:
            raise EvidenceError(STATUS_UNAUTHORIZED, "delivery does not match requested card")
        vid = delivery_vid or vid
        cid = cid or delivery_cid or None
    if not vid:
        raise EvidenceError(STATUS_INVALID, "variant_id, card_id+version or delivery_id is required")

    variant = _variant_row(vid)
    if variant is None:
        if _has_any_news_relation(actor, variant_id=vid, card_id=cid):
            raise EvidenceError(STATUS_VERSION_NOT_FOUND, "requested intelligence version does not exist")
        raise EvidenceError(STATUS_UNAUTHORIZED, "intelligence version not accessible")

    actual_card = str(variant.get("card_id") or "")
    if cid is not None and cid != actual_card:
        if _has_any_news_relation(actor, variant_id=None, card_id=cid):
            raise EvidenceError(STATUS_VERSION_NOT_FOUND, "requested version does not belong to this card")
        raise EvidenceError(STATUS_UNAUTHORIZED, "intelligence version not accessible")

    card = _card_row(actual_card)
    broadcasts = _broadcasts_for_variant(vid)
    deliveries = _delivery_rows(vid, actor)
    if card is None:
        # The card row (original wrapper) is gone: only a holder may be told.
        related = bool(
            deliveries
            or (variant_is_root(variant) and _ownership_row(actual_card, actor))
            or identities_match(actor, variant.get("author_id"))
            or broadcasts
        )
        if related and not is_public_observer(actor):
            raise EvidenceError(STATUS_UNAVAILABLE, "original intelligence material is unavailable")
        if broadcasts and is_public_observer(actor):
            raise EvidenceError(STATUS_UNAVAILABLE, "original intelligence material is unavailable")
        raise EvidenceError(STATUS_UNAUTHORIZED, "intelligence version not accessible")

    access = _news_access(
        actor,
        variant=variant,
        card=card,
        card_id=actual_card,
        deliveries=deliveries,
        broadcasts=broadcasts,
        delivery_id=did,
    )
    if not access["basis"]:
        raise EvidenceError(STATUS_UNAUTHORIZED, "intelligence version not accessible")

    chain, missing_parent = _variant_chain(variant)
    root_variant = chain[0]
    root_variant_id = str(root_variant.get("variant_id") or "")
    relation = _variant_relation(variant)
    card_chain = _root_card(actual_card, card)
    root_card_id = card_chain[0]
    issuance_view = _issuance_view(vid, variant)
    formal_seal = bool(
        issuance_view is not None and issuance_view.get("content_digest_matches") is True
    )
    core = _news_version_core(
        variant,
        card,
        root_card_id=root_card_id,
        root_variant_id=root_variant_id,
        relation=relation,
    )
    content_digest = digest(core)
    text = str(variant.get("text") or "")
    first_broadcast = earliest(b.get("broadcasted_at") for b in broadcasts)
    delivered_at = earliest(access["delivery_event_times"].values())
    ownership_at = None
    if access.get("ownership"):
        ownership_row = access["ownership"]
        ownership_at = iso(ownership_row.get("granted_at"))
        events_for_holder = [
            e["at"]
            for e in _ownership_times(actual_card)
            if normalize_identity(access.get("ownership", {}).get("user_id")) in e.get("to_user_ids", set())
        ]
        ownership_at = earliest(events_for_holder) or ownership_at

    recorded_at = iso(variant.get("published_at") or variant.get("created_at"))
    obtained_candidates: list[object] = []
    obtained_candidates.extend(d for d in access["delivery_event_times"].values() if d)
    if ownership_at:
        obtained_candidates.append(ownership_at)
    if access["authored"]:
        obtained_candidates.append(recorded_at)
    if access["publisher"]:
        obtained_candidates.append(iso(card.get("published_at") or card.get("created_at")))
    if access["public"]:
        obtained_candidates.append(first_broadcast)
    obtained_at = earliest(obtained_candidates)
    suppressed = bool(int(card.get("is_suppressed") or 0))
    visibility_class = "PUBLIC" if access["public"] else "PRIVATE"

    holds = bool(access["owned"] or access["delivered"] or access["authored"] or access["publisher"])
    origin_author = normalize_identity(
        root_variant.get("author_id") or card.get("publisher_id") or variant.get("author_id")
    )
    snapshot = {
        "schema": "news_evidence.news_variant.v1",
        "kind": "news_variant",
        "card_id": actual_card,
        "variant_id": vid,
        "parent_variant_id": str(variant.get("parent_variant_id") or "") or None,
        "root_variant_id": root_variant_id,
        "card_chain": card_chain,
        "root_card_id": root_card_id,
        "version_relation": relation,
        "mutation_depth": int(variant.get("mutation_depth") or 0),
        "text": text,
        "text_digest": sha256_hex(text),
        "card_kind": str(card.get("kind") or ""),
        # Card-level formal tags are wrapper metadata.  Unless this exact
        # version has its own issuance credential, do not present them as a
        # seal the version may have inherited.
        "tags": [
            str(t)
            for t in _json_list(card.get("tags_json"))
            if formal_seal or not is_formal_source_tag(t)
        ],
        "symbols": [str(s) for s in _json_list(card.get("symbols_json"))],
        "publisher_id": normalize_identity(card.get("publisher_id")),
        "author_id": normalize_identity(variant.get("author_id")),
        "published_at": recorded_at,
        "created_at": iso(variant.get("created_at")),
        "parent_card_id": str(card.get("parent_card_id") or "") or None,
        "public_broadcasts": [
            {
                "event_id": b["event_id"],
                "channel": b["channel"],
                "broadcasted_at": b["broadcasted_at"],
                "delivered_count": b["delivered_count"],
            }
            for b in broadcasts if not b.get("listing")
        ],
        "public_first_at": first_broadcast,
        "suppressed": suppressed,
        "publicly_visible_now": bool(access["public"] and not suppressed),
        "source_class": _source_class(
            card, broadcasts, variant_id=vid, variant=variant
        ),
        "issuance": issuance_view,
        "origin_author": origin_author,
        "holding": {
            "basis": list(access["basis"]),
            "owned": bool(access["owned"]),
            "ownership": (
                {
                    "user_id": normalize_identity((access.get("ownership") or {}).get("user_id")),
                    "granted_at": ownership_at,
                    "granter_id": normalize_identity((access.get("ownership") or {}).get("granter_id")),
                }
                if access.get("ownership")
                else None
            ),
            "deliveries": [
                {
                    "delivery_id": str(d.get("delivery_id") or ""),
                    "delivered_at": access["delivery_event_times"].get(str(d.get("delivery_id") or ""))
                    or iso(d.get("delivered_at")),
                    "delivery_reason": str(d.get("delivery_reason") or ""),
                    "from_actor_id": normalize_identity(d.get("from_actor_id")),
                }
                for d in access["delivered"]
            ],
            "authored": bool(access["authored"]),
            "publisher": bool(access["publisher"]),
            "public": bool(access["public"]),
            "obtained_at": obtained_at,
            "delivered_at": delivered_at,
            "disclosed_at": first_broadcast,
        },
        "parent_chain_missing": missing_parent,
    }
    # Market/inventory originals (and same-source rewrites on that card) keep
    # their holding-level public-disclosure rule: buyer-as-author does not
    # bypass a disclose:false item; trusted system, already-public sources and
    # a current holder with effective ``disclose`` are allowed.
    market_public = market_original_disclosure_right(actor, variant, root_row=root_variant)
    if market_public is None:
        public_disclosure = bool(
            access["owned"] or access["authored"] or access["publisher"] or access["public"]
        )
    else:
        public_disclosure = bool(market_public)
    permissions = permission_map(
        read=True,
        hold=holds,
        public_disclosure=public_disclosure,
        resale=bool(access["owned"]),
    )
    origin = {
        "kind": "news",
        "root_card_id": root_card_id,
        "root_variant_id": root_variant_id,
        "origin_author": origin_author,
        "card_chain": card_chain,
        "variant_chain": [str(v.get("variant_id") or "") for v in chain],
    }
    return {
        "kind": "news_variant",
        "evidence_key": f"news:card:{actual_card}:variant:{vid}",
        "version_id": vid,
        "content_digest": content_digest,
        "text_digest": sha256_hex(text),
        "source_group": f"news:{root_card_id}",
        "source_group_source": "derived",
        "visibility_class": visibility_class,
        "assertion_only": False,
        "permissions": permissions,
        "permission_basis": list(access["basis"]),
        "obtained_at": obtained_at,
        "delivered_at": delivered_at,
        "disclosed_at": first_broadcast,
        "recorded_at": recorded_at,
        "snapshot": snapshot,
        "origin": origin,
    }


# ---------------------------------------------------------------------------
# Receipt resolution (contract / ledger events, right events)
# ---------------------------------------------------------------------------


def _news_descendants(
    card_id: str, variant_id: str, *, actor: object | None = None
) -> list[dict[str, Any]]:
    """Later versions whose parent chain includes ``variant_id`` (bounded)."""
    rows = _fetchall(
        "SELECT * FROM news WHERE card_id = ? AND variant_id IS NOT NULL "
        "ORDER BY published_at ASC, created_at ASC LIMIT ?",
        (card_id, _MAX_VARIANTS),
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        if str(row.get("variant_id") or "") == variant_id:
            continue
        parent_id = str(row.get("parent_variant_id") or "").strip()
        seen = {str(row.get("variant_id") or "")}
        found = False
        for _ in range(_MAX_CHAIN):
            if not parent_id:
                break
            if parent_id == variant_id:
                found = True
                break
            if parent_id in seen:
                break
            seen.add(parent_id)
            parent = _variant_row(parent_id)
            if parent is None:
                break
            parent_id = str(parent.get("parent_variant_id") or "").strip()
        if found:
            readable = actor is None or _can_read_variant(actor, row)
            out.append(
                {
                    "variant_id": str(row.get("variant_id") or ""),
                    "parent_variant_id": str(row.get("parent_variant_id") or "") or None,
                    "relation": _variant_relation(row),
                    "published_at": iso(row.get("published_at") or row.get("created_at")),
                    "readable": bool(readable),
                    # Hidden descendants reveal that a later version exists
                    # (rewrite state is free), but neither their author nor a
                    # text-hash oracle for guessing hidden text.
                    "author_id": normalize_identity(row.get("author_id")) if readable else None,
                    "text_digest": sha256_hex(str(row.get("text") or "")) if readable else None,
                }
            )
    return out
