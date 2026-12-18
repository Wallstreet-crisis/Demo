"""Blueprint shelf quoting helpers for the P1.4 black market.

Kept separate so ``news_market.py`` stays under the file-size budget.  The
helpers only build server-authored quotes through
``NewsMarketService.create_offer``; pricing, stock and purchase remain in the
market service.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from typing import Any, Optional, Sequence

from ifrontier.domain.news.prototypes import NewsPrototype, prototype_registry
from ifrontier.infra.sqlite import news_market as market_db
from ifrontier.services.news_market_common import (
    MarketError,
    _default_symbols,
    atomic_market_write,
    iso_utc,
    norm_actor,
    now_dt,
)


def make_blueprint_offer(
    service: Any,
    bp: NewsPrototype,
    price: float,
    *,
    actor: str,
    now_value: datetime,
    valid_until: str,
    symbols_pool: Sequence[str],
) -> Optional[dict]:
    mode = bp.resolve_store_trigger_mode().value
    requires = bool(getattr(bp, "store_requires_symbols", False))
    assigned = symbols_pool[0] if requires and symbols_pool else None
    templates = list(getattr(bp, "templates", []) or [])
    template = random.choice(templates) if templates else str(bp.description or bp.kind)
    truth = dict(getattr(bp, "behavior_bindings", {}) or {})
    image_pool = list(getattr(bp, "image_pool", []) or [])
    offer = service.create_offer(
        buyer_user_id=actor,
        kind=bp.kind,
        blueprint_id=bp.full_id,
        source="blueprint",
        delivery_mode=mode,
        price_cash=float(price),
        text_template=template,
        description=str(bp.description or ""),
        truth_payload=truth,
        tags=list(getattr(bp, "tags", []) or []),
        rarity=str(getattr(bp.rarity, "value", bp.rarity)),
        faction=bp.faction,
        image_uri=(random.choice(image_pool) if image_pool else None),
        chain_kind=bp.resolve_store_chain_kind() if mode == "AUTO_CHAIN" else None,
        chain_defaults=bp.resolve_store_chain_defaults() if mode == "AUTO_CHAIN" else {},
        requires_symbols=requires,
        assigned_symbol=assigned,
        valid_until=valid_until,
        now=now_value,
    )
    return market_db.get_offer(offer["offer_id"])


def ensure_blueprint_offer(
    service: Any,
    actor: str,
    kind: str,
    *,
    now: datetime | str | None = None,
) -> dict:
    """One server-priced blueprint quote for a legacy kind-only request.

    Reuses the actor's active quote when present; otherwise creates one at the
    blueprint's server price (never at a client price).  Multiple prototypes
    for the same kind are refused instead of picking the first.
    """
    service.ensure_schema()
    player = norm_actor(actor)
    kind_key = str(kind or "").strip().upper()
    now_value = now_dt(now)
    now_iso = iso_utc(now_value)
    with atomic_market_write():
        market_db.expire_stale_offers(now_iso=now_iso, buyer_user_id=player)
        matches = [
            row
            for row in market_db.list_offers_for_buyer(player)
            if str(row.get("audience")) == "USER"
            and str(row.get("source")) == "blueprint"
            and str(row.get("kind") or "").upper() == kind_key
            and str(row.get("valid_until")) > now_iso
        ]
        if len(matches) > 1:
            raise MarketError(
                "AMBIGUOUS_OFFER",
                f"{len(matches)} active quotes match kind {kind_key}; pass offer_id",
                status_code=409,
            )
        if matches:
            return service._offer_view(matches[0])
        pool = prototype_registry.find_by_kind(kind_key)
        if not pool:
            raise MarketError("OFFER_NOT_FOUND", f"unknown kind {kind_key}", status_code=404)
        if len(pool) > 1:
            raise MarketError(
                "AMBIGUOUS_OFFER",
                f"{len(pool)} blueprints match kind {kind_key}; pass offer_id",
                status_code=409,
            )
        bp = pool[0]
        row = make_blueprint_offer(
            service,
            bp,
            float(bp.resolve_store_price_cash()),
            actor=player,
            now_value=now_value,
            valid_until=iso_utc(now_value + timedelta(hours=1)),
            symbols_pool=_default_symbols(),
        )
        if row is None:
            raise MarketError("OFFER_NOT_FOUND", f"cannot quote kind {kind_key}", status_code=409)
        return service._offer_view(row)


__all__ = ["ensure_blueprint_offer", "make_blueprint_offer"]
