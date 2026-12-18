"""Read-only HTTP surface for the unified intelligence-delivery boundary.

Mount with ``app.include_router(world_delivery_api.router)`` from ``app/main.py``
(lead integration; this module deliberately does not edit ``main.py`` or
``api.py``).  The routes are observer-scoped and read-only:

* ``GET /world/delivery/plans/{plan_id}`` -- the authenticated player's own
  receipts plus already-public steps; candidate pools, other recipients and
  shortfall internals are withheld;
* ``GET /world/delivery/receipts`` -- the authenticated player's own actual
  receipts (clue produced/delivered/effective/public times);
* ``GET /world/delivery/variants/{variant_id}/access`` -- whether the
  authenticated player may read that exact version (public broadcast, own
  receipt, author/publisher/owner).

Author plan registration is not a player write: templates/authors put the plan
in ``cards[*].success_criteria.delivery_plan`` (auto-registered by the tick) or
a host calls ``news_delivery.register_plan``.  No route here advances time,
ticks, registers host plans or accepts a client cutoff; reads use the room
economic clock through the existing information-economy plumbing.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from ifrontier.app.information_support import (
    call_read,
    prepare_read,
)
from ifrontier.services import news_delivery

router = APIRouter()


@router.get("/world/delivery/plans/{plan_id}")
async def get_delivery_plan_timeline(plan_id: str, request: Request) -> dict[str, Any]:
    """Observer-scoped timeline of one authored delivery plan."""
    observer = prepare_read(request)

    def _read() -> dict[str, Any]:
        # The token actor is always the observer; never accept an observer from
        # the query string.  ``as_of`` is intentionally not exposed.
        return news_delivery.get_plan_timeline(plan_id, observer=observer)

    return call_read(_read)


@router.get("/world/delivery/receipts")
async def list_own_delivery_receipts(request: Request) -> dict[str, Any]:
    """Actual receipts of the authenticated observer."""
    observer = prepare_read(request)

    def _read() -> dict[str, Any]:
        items = news_delivery.list_observer_receipts(observer)
        return {"observer": observer, "items": items}

    return call_read(_read)


@router.get("/world/delivery/variants/{variant_id}/access")
async def get_delivery_variant_access(variant_id: str, request: Request) -> dict[str, Any]:
    """Whether the authenticated observer may read this exact version."""
    observer = prepare_read(request)

    def _read() -> dict[str, Any]:
        return {
            "variant_id": str(variant_id),
            "observer": observer,
            "allowed": news_delivery.observer_can_read_variant(observer, variant_id),
        }

    return call_read(_read)
