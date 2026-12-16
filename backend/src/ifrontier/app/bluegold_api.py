"""Admin entry points for the playable blue-gold backlog (设计/10 §6 H).

``/admin/bluegold/*`` is protected by the existing ``AuthzMiddleware`` admin
token check (``/admin`` prefix).  The only unauthenticated route is the public
chronicle, which serves public entries only.

Call chain::

    admin HTTP -> BlueGoldScenarioService
        -> rights.issue / cancel / verify (verifiable backup shipping slot)
        -> NewsService.create_card / emit_variant / deliver_variant /
           broadcast_variant (public tender, private briefs, receipts, result,
           personal reviews)
        -> ContractService.create_contract / sign_contract / activate_contract /
           run_rules / terminate_contract (broker info, bank repayment,
           logistics closing, ordinary-customer sale, external flows)

Players use the existing routes: ``POST /contracts/{id}/sign``,
``/activate``, ``/run_rules`` (with their own player token), and
``GET /news/inbox/{player_id}`` / ``GET /news/public/feed``.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ifrontier.services.bluegold import (
    DEFAULT_CUSTOMER_OFFER,
    SCENARIO_SEED,
    BlueGoldScenarioService,
)


router = APIRouter()


class BlueGoldStartRequest(BaseModel):
    seed: int = SCENARIO_SEED
    external_outcome: str = "B"
    customer_offer: float = DEFAULT_CUSTOMER_OFFER
    financing_mode: str = "entrusted"


def _service() -> BlueGoldScenarioService:
    return BlueGoldScenarioService()


def _run(fn, *args, **kwargs) -> Dict[str, Any]:
    try:
        return fn(*args, **kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/admin/bluegold/start")
async def bluegold_start(req: Optional[BlueGoldStartRequest] = None) -> Dict[str, Any]:
    payload = req or BlueGoldStartRequest()
    return _run(
        _service().start,
        seed=payload.seed,
        external_outcome=payload.external_outcome,
        customer_offer=payload.customer_offer,
        financing_mode=payload.financing_mode,
    )


@router.post("/admin/bluegold/resolve")
async def bluegold_resolve() -> Dict[str, Any]:
    return _run(_service().resolve_external)


@router.post("/admin/bluegold/next-day")
async def bluegold_next_day() -> Dict[str, Any]:
    return _run(_service().next_day)


@router.get("/admin/bluegold/state")
async def bluegold_state() -> Dict[str, Any]:
    return _run(_service().get_state)


@router.get("/bluegold/chronicle")
async def bluegold_chronicle() -> Dict[str, Any]:
    """Public chronicle of the blue-gold backlog (public fields only)."""
    return _run(_service().get_public_chronicle)
