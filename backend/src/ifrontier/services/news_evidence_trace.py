"""Source re-verification (``trace_pack``) and actor-scoped holdings search.

``refresh_item_source`` re-reads the live source and reports drift/unavailability
without rewriting the immutable snapshot.  ``search_holdings`` is a read-only
projection over the existing news ownership/inbox rows for future secretary
retrieval; it never copies rows into a new inventory.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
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

from ifrontier.services.news_evidence_primitives import *  # noqa: F401,F403
from ifrontier.services.news_evidence_news import *  # noqa: F401,F403
from ifrontier.services.news_evidence_records import *  # noqa: F401,F403

__all__ = [
    "refresh_item_source",
    "_held_variant_entries",
    "_delivery_times_multi",
    "search_holdings",
    "contract_evidence_visible",
    "contract_terms_digest",
    "resolve_source_group_override",
]


def refresh_item_source(item: Mapping[str, Any], actor: object, *, attestation: Any | None = None) -> dict[str, Any]:
    """Re-read the live source and compare it with the immutable snapshot.

    The stored version is never replaced.  A later correction appears as a
    descendant version; an unavailable source leaves the snapshot intact and
    reports ``UNAVAILABLE``/``VERSION_NOT_FOUND``/``UNAUTHORIZED`` instead.
    """
    kind = str(item.get("kind") or "")
    snapshot = dict(item.get("snapshot") or {})
    digest_before = str(item.get("content_digest") or "")
    observed_at = now_iso()
    try:
        if kind == "news_variant":
            vid = str(snapshot.get("variant_id") or "")
            cid = str(snapshot.get("card_id") or "")
            variant = _variant_row(vid) if vid else None
            if variant is None:
                related = _has_any_news_relation(actor, variant_id=vid or None, card_id=cid or None)
                status = STATUS_VERSION_NOT_FOUND if related else STATUS_UNAUTHORIZED
                return {
                    "source_status": status,
                    "digest_match": None,
                    "current_digest": None,
                    "observed_at": observed_at,
                    "later_versions": [],
                    "has_later_version": False,
                }
            card = _card_row(cid or str(variant.get("card_id") or ""))
            if card is None:
                related = bool(
                    _delivery_rows(vid, actor)
                    or _ownership_row(cid, actor)
                    or identities_match(actor, variant.get("author_id"))
                    or _broadcasts_for_variant(vid)
                )
                return {
                    "source_status": STATUS_UNAVAILABLE if related else STATUS_UNAUTHORIZED,
                    "digest_match": None,
                    "current_digest": None,
                    "observed_at": observed_at,
                    "later_versions": [],
                    "has_later_version": False,
                }
            deliveries = _delivery_rows(vid, actor)
            broadcasts = _broadcasts_for_variant(vid)
            access = _news_access(
                actor, variant=variant, card=card, card_id=str(variant.get("card_id") or ""),
                deliveries=deliveries, broadcasts=broadcasts,
            )
            if not access["basis"]:
                return {
                    "source_status": STATUS_UNAUTHORIZED,
                    "digest_match": None,
                    "current_digest": None,
                    "observed_at": observed_at,
                    "later_versions": [],
                    "has_later_version": False,
                }
            chain, _missing = _variant_chain(variant)
            root_variant_id = str(chain[0].get("variant_id") or "")
            relation = _variant_relation(variant)
            card_chain = _root_card(str(variant.get("card_id") or ""), card)
            core = _news_version_core(
                variant, card, root_card_id=card_chain[0], root_variant_id=root_variant_id, relation=relation
            )
            current_digest = digest(core)
            later = _news_descendants(str(variant.get("card_id") or ""), vid, actor=actor)
            return {
                "source_status": STATUS_OK,
                "digest_match": current_digest == digest_before,
                "current_digest": current_digest,
                "observed_at": observed_at,
                "later_versions": later,
                "has_later_version": bool(later),
            }

        if kind == "receipt":
            eid = str(snapshot.get("event_id") or "")
            row, ref_table = _receipt_event_ref(eid) if eid else (None, None)
            if row is None or ref_table != snapshot.get("ref_table"):
                return {
                    "source_status": STATUS_UNAVAILABLE,
                    "digest_match": None,
                    "current_digest": None,
                    "observed_at": observed_at,
                    "later_versions": [],
                    "has_later_version": False,
                }
            try:
                resolved = resolve_receipt(actor, event_id=eid)
                current_digest = resolved["content_digest"]
                return {
                    "source_status": STATUS_OK,
                    "digest_match": current_digest == digest_before,
                    "current_digest": current_digest,
                    "observed_at": observed_at,
                    "later_versions": [],
                    "has_later_version": False,
                }
            except EvidenceError as exc:
                return {
                    "source_status": exc.status,
                    "digest_match": None,
                    "current_digest": None,
                    "observed_at": observed_at,
                    "later_versions": [],
                    "has_later_version": False,
                }

        if kind == "attestation_claim":
            claim_id = str(snapshot.get("claim_id") or "")
            try:
                resolved = resolve_claim(actor, claim_id=claim_id, attestation=attestation)
            except EvidenceError as exc:
                return {
                    "source_status": STATUS_UNAVAILABLE,
                    "digest_match": None,
                    "current_digest": None,
                    "observed_at": observed_at,
                    "later_versions": [],
                    "has_later_version": False,
                }
            return {
                "source_status": STATUS_OK,
                "digest_match": resolved["content_digest"] == digest_before,
                "current_digest": resolved["content_digest"],
                "observed_at": observed_at,
                "later_versions": [],
                "has_later_version": False,
                "current_validity_status": resolved["snapshot"].get("validity_status"),
                "current_superseded_by_claim_id": resolved["snapshot"].get("superseded_by_claim_id"),
            }

        if kind == "chat_message":
            mid = str(snapshot.get("message_id") or "")
            message, thread = _chat_message_row(mid) if mid else (None, None)
            if message is None or thread is None:
                return {
                    "source_status": STATUS_UNAVAILABLE,
                    "digest_match": None,
                    "current_digest": None,
                    "observed_at": observed_at,
                    "later_versions": [],
                    "has_later_version": False,
                }
            try:
                resolved = resolve_chat_message(actor, message_id=mid)
            except EvidenceError as exc:
                return {
                    "source_status": exc.status,
                    "digest_match": None,
                    "current_digest": None,
                    "observed_at": observed_at,
                    "later_versions": [],
                    "has_later_version": False,
                }
            return {
                "source_status": STATUS_OK,
                "digest_match": resolved["content_digest"] == digest_before,
                "current_digest": resolved["content_digest"],
                "observed_at": observed_at,
                "later_versions": [],
                "has_later_version": False,
            }

        if kind == "declaration":
            did = str(snapshot.get("declaration_id") or "")
            from ifrontier.infra.sqlite import news_evidence as evidence_db

            declaration = evidence_db.get_declaration(did) if did else None
            if declaration is None:
                return {
                    "source_status": STATUS_UNAVAILABLE,
                    "digest_match": None,
                    "current_digest": None,
                    "observed_at": observed_at,
                    "later_versions": [],
                    "has_later_version": False,
                }
            if not (
                identities_match(actor, declaration.get("declared_by"))
                or identities_match(actor, declaration.get("recorded_by"))
            ):
                return {
                    "source_status": STATUS_UNAUTHORIZED,
                    "digest_match": None,
                    "current_digest": None,
                    "observed_at": observed_at,
                    "later_versions": [],
                    "has_later_version": False,
                }
            resolved = declaration_item(declaration)
            return {
                "source_status": STATUS_OK,
                "digest_match": resolved["content_digest"] == digest_before,
                "current_digest": resolved["content_digest"],
                "observed_at": observed_at,
                "later_versions": [],
                "has_later_version": False,
            }
    except EvidenceError as exc:
        return {
            "source_status": exc.status,
            "digest_match": None,
            "current_digest": None,
            "observed_at": observed_at,
            "later_versions": [],
            "has_later_version": False,
        }
    return {
        "source_status": STATUS_UNAVAILABLE,
        "digest_match": None,
        "current_digest": None,
        "observed_at": observed_at,
        "later_versions": [],
        "has_later_version": False,
        "reason": "unsupported evidence kind",
    }


# ---------------------------------------------------------------------------
# Structured holdings search (existing news inventory, read-only)
# ---------------------------------------------------------------------------


def _held_variant_entries(owner_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
    """List versions the actor currently owns, received or authored.

    This is a read-only projection over the existing news tables for future
    secretary retrieval; it never copies rows into an evidence inventory.
    """
    actor = normalize_identity(owner_id)
    if not actor or is_public_observer(actor):
        return []
    ids = sorted(identity_variants(actor))
    marks = ",".join("?" for _ in ids)
    entries: dict[str, dict[str, Any]] = {}

    # Owned cards: ownership opens only the root version.  Other versions the
    # actor may lawfully read are added below via delivery or authorship; a
    # card owner has no automatic right to someone else's private derivative.
    owned_cards = _fetchall(
        f"SELECT no.card_id, no.granted_at, no.granter_id FROM news_ownership no "
        f"WHERE no.user_id IN ({marks})", tuple(ids)
    )
    for owned in owned_cards:
        card_id = str(owned.get("card_id") or "")
        card = _card_row(card_id)
        if card is None:
            continue
        grant_times = [
            e["at"]
            for e in _ownership_times(card_id)
            if normalize_identity(owned.get("user_id")) in e.get("to_user_ids", set())
        ]
        owned_at = earliest(grant_times) or iso(owned.get("granted_at"))
        variants = _fetchall(
            "SELECT * FROM news WHERE card_id = ? AND variant_id IS NOT NULL "
            "AND (parent_variant_id IS NULL OR trim(parent_variant_id) = '') "
            "ORDER BY published_at ASC, created_at ASC LIMIT ?",
            (card_id, _MAX_VARIANTS),
        )
        for variant in variants:
            vid = str(variant.get("variant_id") or "")
            entry = entries.setdefault(
                vid, {"variant": variant, "card": card, "bases": [], "owned": False, "deliveries": []}
            )
            if "OWNERSHIP" not in entry["bases"]:
                entry["bases"].append("OWNERSHIP")
            entry["owned"] = True
            entry.setdefault("owned_at", owned_at)
        if not variants:
            # A card without versions still exposes its root wrapper for reference.
            continue

    # Inbox deliveries (non-BROADCAST).
    deliveries = _fetchall(
        f"SELECT * FROM news_deliveries WHERE to_player_id IN ({marks}) "
        f"ORDER BY delivered_at DESC LIMIT ?",
        (*ids, int(limit)),
    )
    delivery_times = _delivery_times_multi(deliveries)
    for delivery in deliveries:
        if str(delivery.get("delivery_reason") or "").upper() == "BROADCAST":
            continue
        vid = str(delivery.get("variant_id") or "")
        variant = _variant_row(vid)
        if variant is None:
            continue
        card = _card_row(str(variant.get("card_id") or ""))
        if card is None:
            continue
        entry = entries.setdefault(
            vid, {"variant": variant, "card": card, "bases": [], "owned": False, "deliveries": []}
        )
        if "INBOX" not in entry["bases"]:
            entry["bases"].append("INBOX")
        if str(delivery.get("delivery_reason") or "").upper() == "PURCHASED" and "PURCHASED" not in entry["bases"]:
            entry["bases"].append("PURCHASED")
        at = delivery_times.get(str(delivery.get("delivery_id") or ""))
        entry.setdefault("deliveries", []).append(
            {
                "delivery_id": str(delivery.get("delivery_id") or ""),
                "delivered_at": at,
                "delivery_reason": str(delivery.get("delivery_reason") or ""),
                "from_actor_id": normalize_identity(delivery.get("from_actor_id")),
            }
        )
        candidate = at or iso(delivery.get("delivered_at"))
        if candidate and (not entry.get("inbox_at") or candidate < entry["inbox_at"]):
            entry["inbox_at"] = candidate

    # Authored variants.
    variants = _fetchall(
        f"SELECT * FROM news WHERE author_id IN ({marks}) ORDER BY published_at ASC LIMIT ?",
        (*ids, int(limit)),
    )
    for variant in variants:
        vid = str(variant.get("variant_id") or "")
        card = _card_row(str(variant.get("card_id") or ""))
        if card is None:
            continue
        entry = entries.setdefault(
            vid, {"variant": variant, "card": card, "bases": [], "owned": False, "deliveries": []}
        )
        if "AUTHOR" not in entry["bases"]:
            entry["bases"].append("AUTHOR")
        entry.setdefault("authored_at", iso(variant.get("published_at") or variant.get("created_at")))

    out: list[dict[str, Any]] = []
    for vid, entry in entries.items():
        variant = entry["variant"]
        card = entry["card"]
        chain, _missing = _variant_chain(variant)
        root_variant = chain[0]
        relation = _variant_relation(variant)
        card_chain = _root_card(str(card.get("card_id") or ""), card)
        broadcasts = _broadcasts_for_variant(vid)
        obtained = earliest(
            [
                entry.get("owned_at"),
                entry.get("inbox_at"),
                entry.get("authored_at"),
                earliest(b["broadcasted_at"] for b in broadcasts),
            ]
        )
        out.append(
            {
                "version_id": vid,
                "card_id": str(card.get("card_id") or ""),
                "root_card_id": card_chain[0],
                "root_variant_id": str(root_variant.get("variant_id") or ""),
                "parent_variant_id": str(variant.get("parent_variant_id") or "") or None,
                "relation": relation,
                "card_kind": str(card.get("kind") or ""),
                "author_id": normalize_identity(variant.get("author_id")),
                "publisher_id": normalize_identity(card.get("publisher_id")),
                "published_at": iso(variant.get("published_at") or variant.get("created_at")),
                "obtained_at": obtained,
                "source_group": f"news:{card_chain[0]}",
                "basis": sorted(set(entry["bases"])),
                "owned": bool(entry.get("owned")),
                "public_broadcast": bool(broadcasts),
                "public_first_at": earliest(b["broadcasted_at"] for b in broadcasts),
                "deliveries": entry.get("deliveries") or [],
                "text": str(variant.get("text") or ""),
            }
        )
    out.sort(key=lambda item: (item.get("obtained_at") or "", item.get("version_id") or ""), reverse=True)
    return out[: int(limit)]


def _delivery_times_multi(deliveries: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    ids = [str(d.get("delivery_id") or "") for d in deliveries if d.get("delivery_id")]
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    aliases = _event_aliases("news.delivered")
    rows = _fetchall(
        f"SELECT occurred_at, payload_json FROM events WHERE event_type IN ({','.join('?' for _ in aliases)}) "
        f"AND json_extract(payload_json, '$.delivery_id') IN ({marks})",
        (*aliases, *ids),
    )
    out: dict[str, str] = {}
    for row in rows:
        payload = _json_obj(row.get("payload_json"))
        did = str(payload.get("delivery_id") or "")
        at = iso(row.get("occurred_at"))
        if did and at and (did not in out or at < out[did]):
            out[did] = at
    return out


def search_holdings(
    owner_id: str,
    *,
    basis: str | None = None,
    card_id: str | None = None,
    variant_id: str | None = None,
    source_group: str | None = None,
    since: object | None = None,
    until: object | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Structured, actor-scoped query over the existing private intel holdings."""
    entries = _held_variant_entries(owner_id, limit=max(50, int(limit) * 3))
    since_iso = iso(since) if since is not None else None
    until_iso = iso(until) if until is not None else None
    wanted_basis = str(basis or "").strip().upper() or None
    out: list[dict[str, Any]] = []
    for entry in entries:
        if wanted_basis and wanted_basis not in entry["basis"]:
            continue
        if card_id and entry["card_id"] != str(card_id):
            continue
        if variant_id and entry["version_id"] != str(variant_id):
            continue
        if source_group and entry["source_group"] != str(source_group):
            continue
        obtained = entry.get("obtained_at")
        if since_iso and (not obtained or obtained < since_iso):
            continue
        if until_iso and (not obtained or obtained > until_iso):
            continue
        out.append(entry)
        if len(out) >= int(limit):
            break
    return out


def contract_evidence_visible(contract_id: str, actor: object) -> bool:
    """Contract parties may read binding metadata (never working papers)."""
    return bool(contract_readable_by(actor, contract_id))


def contract_terms_digest(terms: Any) -> str | None:
    if not isinstance(terms, Mapping):
        return None
    try:
        return sha256_hex(canonical_json(terms))
    except (TypeError, ValueError):
        return None


def resolve_source_group_override(value: object, fallback: str) -> tuple[str, str]:
    raw = str(value or "").strip()
    if not raw:
        return fallback, "derived"
    return f"explicit:{raw}", "explicit"
