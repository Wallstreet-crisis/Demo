"""Shared identity, permission, chain and outcome helpers for news mutations."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_mutation as mut_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services import news_patch
from ifrontier.services.news_evidence_primitives import identity_variants, normalize_identity
from ifrontier.services.news_mutation_claims import (
    ClaimValidationError,
    normalize_visible_claim,
)
from ifrontier.services.news_mutation_pricing import NewsMutationError


_BROADCAST_EVENT_TYPES = ("news.broadcasted", "EventType.NEWS_BROADCASTED")


# ---------------------------------------------------------------------------
# Identity, claim and permission helpers
# ---------------------------------------------------------------------------


def _actor(actor: Any) -> str:
    value = normalize_identity(actor)
    if not value:
        raise NewsMutationError("actor is required", status_code=400, code="ACTOR_REQUIRED")
    return value


def _player_key(actor: Any) -> str:
    """Stable cumulative-billing key for the actual player.

    ``alice`` and ``user:alice`` are the same player; a payer/secretary field,
    branch, version, resale or language switch never changes this key.
    """
    ids = sorted(identity_variants(actor))
    for candidate in ids:
        if candidate.startswith("user:"):
            return candidate
    return ids[0] if ids else normalize_identity(actor)


def _claim_parts(variant_id: str) -> Tuple[Optional[Dict[str, Any]], str, str]:
    row = mut_db.get_claim(variant_id)
    if not row:
        return None, "", ""
    claim = row.get("claim") if isinstance(row.get("claim"), dict) else None
    return claim or None, str(row.get("claim_text") or ""), str(row.get("claim_digest") or "")


def _normalize_claim_for_write(visible_claim: Any) -> Tuple[Optional[Dict[str, Any]], str, str]:
    if visible_claim is None:
        return None, "", ""
    try:
        normalized = normalize_visible_claim(visible_claim)
    except ClaimValidationError as exc:
        raise NewsMutationError(str(exc), code="INVALID_VISIBLE_CLAIM") from exc
    if normalized is None:
        return None, "", ""
    return normalized["claim"], normalized["claim_text"], normalized["claim_digest"]


def _variant_row(variant_id: str) -> Optional[Dict[str, Any]]:
    row = news_db.get_variant(str(variant_id))
    return dict(row) if row is not None else None


def _card_row(card_id: str) -> Optional[Dict[str, Any]]:
    conn = get_connection()
    row = conn.execute(
        "SELECT * FROM news WHERE card_id = ? AND variant_id IS NULL LIMIT 1", (str(card_id),)
    ).fetchone()
    return dict(row) if row is not None else None


def _is_root(row: Dict[str, Any]) -> bool:
    return not str(row.get("parent_variant_id") or "").strip()


def _delivered_to(variant_id: str, actor: Any) -> bool:
    ids = sorted(identity_variants(actor))
    if not ids:
        return False
    marks = ",".join("?" for _ in ids)
    conn = get_connection()
    row = conn.execute(
        f"SELECT 1 FROM news_deliveries WHERE variant_id = ? AND to_player_id IN ({marks}) LIMIT 1",
        (str(variant_id), *ids),
    ).fetchone()
    return row is not None


def _has_public_broadcast(variant_id: str) -> bool:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT 1 FROM events WHERE event_type IN (?, ?) "
            "AND json_extract(payload_json, '$.variant_id') = ? LIMIT 1",
            (*_BROADCAST_EVENT_TYPES, str(variant_id)),
        ).fetchone()
    except Exception:
        return False
    return row is not None


def _owns_card(card_id: str, actor: Any) -> bool:
    ids = sorted(identity_variants(actor))
    if not ids:
        return False
    marks = ",".join("?" for _ in ids)
    conn = get_connection()
    row = conn.execute(
        f"SELECT 1 FROM news_ownership WHERE card_id = ? AND user_id IN ({marks}) LIMIT 1",
        (str(card_id), *ids),
    ).fetchone()
    return row is not None


def can_read_variant(actor: Any, row: Optional[Dict[str, Any]]) -> bool:
    """Whether ``actor`` may lawfully read this specific version.

    Read bases: the version's author/editor, a delivery of that version to the
    actor, a public broadcast of that version, and - only for the root version
    - current card ownership or being the card publisher.  Holding the original
    card does **not** open the whole derived version chain.
    """
    if not row or not row.get("variant_id"):
        return False
    if normalize_identity(actor) == "system":
        # Trusted system caller (GM/studio/tests); not a player route identity.
        return True
    if identities_match_identity(actor, row.get("author_id")):
        return True
    variant_id = str(row.get("variant_id"))
    card_id = str(row.get("card_id") or "")
    if _delivered_to(variant_id, actor):
        return True
    if _has_public_broadcast(variant_id):
        return True
    if _is_root(row):
        if card_id and _owns_card(card_id, actor):
            return True
        card = _card_row(card_id) if card_id else None
        if card is not None and identities_match_identity(actor, card.get("publisher_id")):
            return True
    return False


def identities_match_identity(actor: Any, other: Any) -> bool:
    actor_ids = identity_variants(actor)
    other_ids = identity_variants(other)
    return bool(actor_ids & other_ids)


def _can_issue_on_card(actor: Any, card: Dict[str, Any]) -> bool:
    """Parent-less emit is a fresh issuance, not a free rewrite of a parent.

    Only the card's publisher (or the trusted system caller) may issue another
    top-level version on the card.  Everyone else must use the billed mutation
    path (parent link) so that no uncharged rewrite/variant can be injected.
    """
    if normalize_identity(actor) == "system":
        return True
    if identities_match_identity(actor, card.get("publisher_id")):
        return True
    card_id = str(card.get("card_id") or "")
    if not card_id:
        return False
    # A player-owned original with no publisher identity may issue the first
    # version of their own file; once a root exists they must rewrite through
    # the billed parent path (or republish as a new card).
    conn = get_connection()
    row = conn.execute(
        "SELECT 1 FROM news WHERE card_id = ? AND variant_id IS NOT NULL LIMIT 1", (card_id,)
    ).fetchone()
    if row is None and _owns_card(card_id, actor):
        return True
    return False


def _chain_rows(
    current: Dict[str, Any], *, allow_missing: bool = False
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Walk parents to the root. Returns (root -> current, missing_parent_id)."""
    chain: List[Dict[str, Any]] = [dict(current)]
    seen = {str(current.get("variant_id") or "")}
    cursor = current
    missing: Optional[str] = None
    for _ in range(128):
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
    if missing and not allow_missing:
        raise NewsMutationError("version chain is incomplete", status_code=409, code="CHAIN_INCOMPLETE")
    if missing:
        # Only the contiguous suffix up to the missing parent can be used.
        chain.reverse()
        return chain, missing
    chain.reverse()
    return chain, None


def _chain_depth(chain: Sequence[Dict[str, Any]], row: Dict[str, Any]) -> int:
    if len(chain) > 1 or _is_root(row):
        return len(chain) - 1
    return int(row.get("mutation_depth") or 0)


def _free_layers(actor: Any, chain: Sequence[Dict[str, Any]]) -> List[int]:
    """Layers whose both sides the actor may read for free (1 = direct parent)."""
    depth = len(chain) - 1
    free: List[int] = []
    if depth <= 0:
        return free
    readable = [can_read_variant(actor, row) for row in chain]
    for layer in range(1, depth + 1):
        child_idx = depth - layer + 1
        parent_idx = child_idx - 1
        if readable[child_idx] and readable[parent_idx]:
            free.append(layer)
    return free


def _card_symbols(card: Optional[Dict[str, Any]]) -> List[str]:
    if not card:
        return []
    raw = card.get("symbols") or []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = []
    if isinstance(raw, list):
        return [str(item) for item in raw]
    return []


def _card_kind(card: Optional[Dict[str, Any]], row: Dict[str, Any]) -> str:
    return str((card or {}).get("kind") or row.get("kind") or "UNKNOWN")


def _iso_row_time(row: Dict[str, Any]) -> str:
    return str(row.get("published_at") or row.get("created_at") or "")


# ---------------------------------------------------------------------------
# Quotes and outcomes
# ---------------------------------------------------------------------------


@dataclass
class MutationOutcome:
    new_variant_id: str
    parent_variant_id: str
    source_id: str
    depth: int
    edit_units: int
    units_before: int
    units_after: int
    cost_cents: int
    cost_cash: float
    visible_claim: Optional[Dict[str, Any]]
    claim_text: str
    quote_id: Optional[str]
    pricing: Dict[str, Any]
    diff: Dict[str, Any]
    event_json: EventEnvelopeJson

    @property
    def event_id(self):
        return self.event_json.event_id

    @property
    def correlation_id(self):
        return self.event_json.correlation_id

    def public(self) -> Dict[str, Any]:
        return {
            "new_variant_id": self.new_variant_id,
            "parent_variant_id": self.parent_variant_id,
            "source_id": self.source_id,
            "depth": int(self.depth),
            "is_rewritten": True,
            "rewrite_layers": int(self.depth),
            "issuance": "rewritten",
            "edit_units": int(self.edit_units),
            "units_before": int(self.units_before),
            "units_after": int(self.units_after),
            "cost_cents": int(self.cost_cents),
            "cost_cash": float(self.cost_cash),
            "visible_claim": self.visible_claim,
            "claim_text": self.claim_text,
            "quote_id": self.quote_id,
            "pricing": self.pricing,
            "diff": {
                "digest": self.diff.get("digest") or "",
                "edit_units": int(self.diff.get("edit_units") or 0),
                "insert": int(self.diff.get("insert") or 0),
                "delete": int(self.diff.get("delete") or 0),
                "replace": int(self.diff.get("replace") or 0),
                "changes": self.diff.get("changes") or [],
                "changes_truncated": bool(self.diff.get("changes_truncated")),
            },
            "event_id": str(self.event_json.event_id),
            "event_type": str(self.event_json.event_type),
            "correlation_id": str(self.event_json.correlation_id) if self.event_json.correlation_id else None,
        }


@dataclass
class InspectionOutcome:
    variant_id: str
    layer: int
    depth: int
    window: Dict[str, int]
    window_text: str
    changed: bool
    differences: List[Dict[str, Any]]
    truncated: bool
    has_earlier_layer: bool
    has_later_layer: bool
    digest: str
    free: bool
    replayed: bool
    units_charged: int
    units_before: int
    units_after: int
    cost_cents: int
    cost_cash: float
    quote_id: Optional[str]
    inspection_id: Optional[str]
    pricing: Dict[str, Any]

    def public(self) -> Dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "layer": int(self.layer),
            "depth": int(self.depth),
            "window": self.window,
            "window_text": self.window_text,
            "changed": bool(self.changed),
            "differences": self.differences,
            "truncated": bool(self.truncated),
            "has_earlier_layer": bool(self.has_earlier_layer),
            "has_later_layer": bool(self.has_later_layer),
            "digest": self.digest,
            "free": bool(self.free),
            "replayed": bool(self.replayed),
            "units_charged": int(self.units_charged),
            "units_before": int(self.units_before),
            "units_after": int(self.units_after),
            "cost_cents": int(self.cost_cents),
            "cost_cash": float(self.cost_cash),
            "quote_id": self.quote_id,
            "inspection_id": self.inspection_id,
            "pricing": self.pricing,
        }


