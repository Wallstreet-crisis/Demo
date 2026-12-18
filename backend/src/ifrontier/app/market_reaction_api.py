"""Read-only author/observer queries for bot and market-maker reaction traces.

Mounted under ``/studio`` so the existing ``AuthzMiddleware`` admin-token gate
protects it (design 21 §十, explanation requirement).  The projections contain
only reader-visible material and matching results; hidden truth/risk rolls and
future plot fields never enter the trace rows.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException

from ifrontier.services import market_reaction_trace as trace_service

router = APIRouter()


@router.get("/studio/market-reactions/traces")
async def list_market_reaction_traces(
    account_id: Optional[str] = None,
    role: Optional[str] = None,
    variant_id: Optional[str] = None,
    card_id: Optional[str] = None,
    guidance_id: Optional[str] = None,
    noticed: Optional[bool] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    traces: List[Dict[str, Any]] = trace_service.list_traces(
        account_id=account_id,
        role=role,
        variant_id=variant_id,
        card_id=card_id,
        guidance_id=guidance_id,
        noticed=noticed,
        limit=limit,
    )
    return {"traces": traces, "count": len(traces)}


@router.get("/studio/market-reactions/traces/{trace_id}")
async def get_market_reaction_trace(trace_id: str) -> Dict[str, Any]:
    trace = trace_service.get_trace(trace_id)
    if trace is None:
        raise HTTPException(status_code=404, detail="reaction trace not found")
    return trace
