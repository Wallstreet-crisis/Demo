"""Shared identity, permission, chain and outcome helpers for news mutations."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_mutation as mut_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services import news_patch
from ifrontier.services.news_access import (
    can_read_variant as _shared_can_read_variant,
    is_trusted_system_actor,
)
from ifrontier.services.news_evidence_primitives import identity_variants, normalize_identity
from ifrontier.services.news_mutation_claims import (
    ClaimValidationError,
    normalize_visible_claim,
)
from ifrontier.services.news_mutation_pricing import NewsMutationError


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

    Delegates to :func:`ifrontier.services.news_access.can_read_variant` so
    mutation, views, patch inspection and the evidence resolver share one
    rule.  Holding the original card does **not** open the whole derived
    version chain.
    """
    return _shared_can_read_variant(actor, row)


def identities_match_identity(actor: Any, other: Any) -> bool:
    actor_ids = identity_variants(actor)
    other_ids = identity_variants(other)
    return bool(actor_ids & other_ids)


def _card_has_any_variant(card_id: str) -> bool:
    conn = get_connection()
    row = conn.execute(
        "SELECT 1 FROM news WHERE card_id = ? AND variant_id IS NOT NULL LIMIT 1",
        (str(card_id),),
    ).fetchone()
    return row is not None


def _card_has_pending_holding(card_id: str) -> bool:
    """A market/inventory-backed card whose delivered version is not out yet.

    MANUAL holdings activate through the inventory boundary (and AUTO_CHAIN
    system chains emit their runtime root in the tick).  A player must not
    pre-empt that server-authored first version with a free parent-less emit.
    """
    try:
        row = get_connection().execute(
            "SELECT 1 FROM news_inventory_instances "
            "WHERE card_id = ? AND variant_id IS NULL LIMIT 1",
            (str(card_id),),
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None


def _card_is_system_scheduled(card: Dict[str, Any]) -> bool:
    """A template/chain card whose runtime root is published by the tick."""
    return bool(
        str(card.get("scheduled_at") or "").strip()
        or str(card.get("parent_card_id") or "").strip()
    )


def _can_issue_on_card(actor: Any, card: Dict[str, Any]) -> bool:
    """Whether ``actor`` may emit a parent-less root on ``card`` right now.

    The first (root) version may be issued for free by the card's publisher or
    by a current owner of an empty card.  Once the card already has a root
    version, a non-trusted publisher/owner must not mint another free
    parent-less root: they use the billed parent-linked mutation path (or a
    new independent card).  Trusted system formal corrections/issuances may
    still add a new parent-less root.  Unrelated actors are refused generically
    (the caller answers "card not accessible").

    Two system-owned first-root paths are also reserved for the trusted
    machinery: a pending market/inventory holding (MANUAL activation or
    AUTO_CHAIN) and a system-scheduled/prewritten scenario or chain card.
    The player-facing emit must not pre-empt their server-authored root.

    Raises a specific business error (``CARD_ALREADY_ISSUED`` /
    ``MARKET_ACTIVATION_REQUIRED`` / ``SYSTEM_SCHEDULED_CARD``) only for an
    actor already related to the card (publisher or current owner), so the
    refusal is explainable without leaking anything about unrelated cards.
    """
    card_id = str(card.get("card_id") or "")
    if not card_id:
        return False
    if is_trusted_system_actor(actor):
        return True
    related = identities_match_identity(actor, card.get("publisher_id")) or _owns_card(
        card_id, actor
    )
    if _card_has_any_variant(card_id):
        if related:
            raise NewsMutationError(
                "this card already has a published version; edit it through a billed rewrite "
                "or publish a new independent card",
                status_code=409,
                code="CARD_ALREADY_ISSUED",
            )
        return False
    if _card_has_pending_holding(card_id):
        if related:
            raise NewsMutationError(
                "this card is a market holding; activate it through the inventory boundary",
                status_code=409,
                code="MARKET_ACTIVATION_REQUIRED",
            )
        return False
    if _card_is_system_scheduled(card):
        if related:
            raise NewsMutationError(
                "this card is a system-scheduled or prewritten scenario card; "
                "its version is published by the scenario tick",
                status_code=409,
                code="SYSTEM_SCHEDULED_CARD",
            )
        return False
    return related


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
