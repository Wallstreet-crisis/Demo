"""AUTO_CHAIN expansion helpers for the P1.4 black market.

Kept in a separate module so the main quote/purchase service stays readable and
under the file-size budget.  The helpers only drive the existing
``NewsService`` card creation and ``start_chain`` machinery; they do not own
pricing, stock, rights or inventory rows.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence
from uuid import UUID

from ifrontier.services.news_market_common import (
    MarketError,
    _default_symbols,
    _topo_sort_chain_tree,
    iso_utc,
)


def expand_declared_chain_tree(
    *,
    news_service: Any,
    chain_tree: Sequence[Mapping[str, Any]],
    root_card_id: str,
    actor: str,
    purchase_id: str,
    base_time: datetime,
    symbols: Sequence[str],
    tags: Sequence[str],
    correlation_id: UUID,
    now: datetime,
    remember: Optional[Callable[[Any], Any]] = None,
) -> tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Create the declared child cards of a ``chain_tree`` purchase.

    Mirrors the legacy expansion semantics: topological order, cumulative
    ``scheduled_delay_seconds``, parent links, ``store_chain`` tag, chain truth
    keys and per-node ``activation_prob``.  Every created card event is passed
    to ``remember`` for the post-commit WebSocket fan-out.
    """
    ordered = _topo_sort_chain_tree([dict(n) for n in chain_tree])
    node_to_card: Dict[str, str] = {}
    cumulative: Dict[str, int] = {}
    node_summaries: List[Dict[str, Any]] = []
    for node in ordered:
        node_id = str(node.get("node_id") or "")
        if not node_id:
            raise MarketError("INVALID_CHAIN_TREE", "chain tree node_id is required", status_code=400)
        parent_node_id = node.get("parent_node_id")
        if parent_node_id and str(parent_node_id) in node_to_card:
            parent_card_id = node_to_card[str(parent_node_id)]
            cumulative[node_id] = cumulative.get(str(parent_node_id), 0) + int(
                node.get("scheduled_delay_seconds") or 0
            )
        else:
            parent_card_id = root_card_id
            cumulative[node_id] = int(node.get("scheduled_delay_seconds") or 0)
        node_symbols = list(node.get("symbols") or []) or list(symbols)
        node_tags = list(node.get("tags") or tags)
        node_tags.append("store_chain")
        node_truth = dict(node.get("truth_payload") or {})
        node_truth.update(
            {
                "purchase_event_id": purchase_id,
                "chain_node_id": node_id,
                "parent_chain_node_id": parent_node_id,
                "market_purchase_id": purchase_id,
            }
        )
        scheduled_at = iso_utc(base_time + timedelta(seconds=cumulative[node_id]))
        child_kind = str(node.get("kind") or "RUMOR").upper()
        child_card_id, child_event = news_service.create_card(
            kind=child_kind,
            image_anchor_id=None,
            image_uri=None,
            truth_payload=node_truth,
            symbols=node_symbols,
            tags=node_tags,
            actor_id=actor,
            rarity="COMMON",
            correlation_id=correlation_id,
            parent_card_id=parent_card_id,
            activation_prob=float(node.get("activation_prob", 1.0)),
            scheduled_at=scheduled_at,
            now=now,
        )
        if remember is not None:
            remember(child_event)
        node_to_card[node_id] = child_card_id
        node_summaries.append(
            {
                "node_id": node_id,
                "card_id": child_card_id,
                "kind": child_kind,
                "scheduled_at": scheduled_at,
                "parent_card_id": parent_card_id,
                "parent_node_id": parent_node_id,
            }
        )
    chain_info = {
        "mode": "CHAIN_TREE",
        "root_card_id": root_card_id,
        "node_count": len(node_summaries),
        "nodes": node_summaries,
    }
    return node_summaries, chain_info


def start_system_chain(
    *,
    starter: Callable[..., Dict[str, Any]],
    news_service: Any,
    content: Mapping[str, Any],
    kind_key: str,
    actor: str,
    symbols: Sequence[str],
    correlation_id: UUID,
    now: datetime,
    remember: Optional[Callable[[Any], Any]] = None,
) -> Dict[str, Any]:
    """Start a system chain through the existing ``start_chain`` implementation."""
    chain_kind = str(content.get("chain_kind") or kind_key).upper()
    defaults = dict(content.get("chain_defaults") or {})
    chain_symbols = list(symbols) or _default_symbols()
    result = starter(
        kind=chain_kind,
        actor_id=actor,
        t0_seconds=int(defaults.get("t0_seconds", 60)),
        omen_interval_seconds=int(defaults.get("omen_interval_seconds", 10)),
        abort_probability=float(defaults.get("abort_probability", 0.3)),
        grant_count=int(defaults.get("grant_count", 2)),
        seed=int(defaults.get("seed", 1)),
        symbols=chain_symbols,
        correlation_id=correlation_id,
        now=now,
    )
    card_id = str(result["major_card_id"])
    chain_id = str(result["chain_id"])
    if remember is not None:
        remember(result.get("card_created_event"))
        remember(result.get("chain_started_event"))
    ownership_event = news_service.grant_ownership(
        card_id=card_id,
        to_user_id=actor,
        granter_id="system",
        correlation_id=correlation_id,
        now=now,
    )
    if remember is not None:
        remember(ownership_event)
    return {
        "card_id": card_id,
        "chain_id": chain_id,
        "chain_kind": chain_kind,
        "defaults": defaults,
        "chain_info": {
            "mode": "SYSTEM_CHAIN",
            "chain_id": chain_id,
            "root_card_id": card_id,
            "chain_kind": chain_kind,
            "chain_defaults": defaults,
        },
    }


__all__ = ["expand_declared_chain_tree", "start_system_chain"]
