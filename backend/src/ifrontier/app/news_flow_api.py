"""Player-facing M2-A routes: manual forward and own-receipt comparison.

Mounted by ``app.main``.  Routes derive the acting player from the verified room
session token only (never a body/query actor):

* ``POST /news/forward`` — targeted forward of a readable version to named
  players or the actor's followers; real recipients get a real delivery after a
  positive transfer delay; replays with the same request key return the stored
  result and create nothing new.
* ``GET /news/flow/received`` — own receipts deduplicated per exact version and
  grouped by same source (projections in ``services.news_flow_read``).
* ``GET /news/flow/compare`` — own received same-source versions ordered by
  first arrival with text and visible lineage only (unreceived versions, hidden
  authors, patches and hidden truth are never returned).

Read projections are pure reads built from ``news_deliveries`` + ``news`` only
(no DDL on GET).
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ifrontier.app.information_support import (
    call_read,
    parse_model,
    prepare_read,
    prepare_write,
    raw_json_body,
    run_write,
)
from ifrontier.infra.sqlite import news_flow as flow_db
from ifrontier.services import news_propagation
from ifrontier.services.news_flow_read import compare_payload, received_payload
from ifrontier.services.news_flow_stats import NewsFlowError

_log = logging.getLogger(__name__)
router = APIRouter()

FORWARD_ENDPOINT = "POST /news/forward"
GENERIC_NOT_FOUND = "not found or not accessible"


class NewsForwardRequest(BaseModel):
    variant_id: str
    to_player_ids: Optional[List[str]] = None
    followers: bool = False
    request_id: Optional[str] = None
    request_key: Optional[str] = None
    actor_id: Optional[str] = None


def _forward_key(request: Request, *, request_id: Optional[str], request_key: Optional[str]) -> str:
    header_key = str(request.headers.get("idempotency-key") or "").strip()
    body_key = str(request_key or "").strip()
    rid = str(request_id or "").strip()
    if body_key and rid and body_key != rid:
        raise HTTPException(
            status_code=400,
            detail="IDEMPOTENCY_KEY_CONFLICT: request_id and request_key disagree",
        )
    effective_body = body_key or rid
    if header_key and effective_body and header_key != effective_body:
        raise HTTPException(
            status_code=400,
            detail="IDEMPOTENCY_KEY_CONFLICT: Idempotency-Key header and request_id disagree",
        )
    key = header_key or effective_body
    if not key:
        raise HTTPException(
            status_code=400,
            detail="request_id, request_key or Idempotency-Key is required for /news/forward",
        )
    return key


@router.post("/news/forward")
async def news_forward(request: Request):
    """Targeted manual forward (positive delay, real receipt, idempotent)."""
    flow_db.ensure_schema()
    raw = await raw_json_body(request)
    actor = prepare_write(request, raw)
    model = parse_model(NewsForwardRequest, raw)
    key = _forward_key(request, request_id=model.request_id, request_key=model.request_key)
    payload = dict(raw)
    payload["request_key"] = key
    # `request_id` is an accepted alias; the canonical idempotency field is request_key.
    payload.pop("request_id", None)

    def _run(now: datetime, request_key: str) -> Dict[str, Any]:
        try:
            return news_propagation.forward_manual(
                actor=actor,
                variant_id=model.variant_id,
                to_player_ids=model.to_player_ids,
                followers=bool(model.followers),
                request_key=request_key,
                now=now,
            )
        except NewsFlowError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    return run_write(
        request=request,
        actor=actor,
        endpoint=FORWARD_ENDPOINT,
        payload=payload,
        required_schema=(),
        fn=_run,
    )


@router.get("/news/flow/received")
async def news_flow_received(request: Request):
    """Own receipts deduplicated per exact version and grouped by same source."""
    actor = prepare_read(request)
    raw_limit = request.query_params.get("limit", "100")
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="limit must be an integer")
    return call_read(lambda: received_payload(actor, limit=limit))


@router.get("/news/flow/compare")
async def news_flow_compare(request: Request):
    """Own received same-source versions with arrival order and visible lineage."""
    actor = prepare_read(request)
    card_id = request.query_params.get("card_id")
    variant_id = request.query_params.get("variant_id")

    def _read() -> Dict[str, Any]:
        try:
            return compare_payload(actor, card_id=card_id, variant_id=variant_id)
        except NewsFlowError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    return call_read(_read)


__all__ = [
    "FORWARD_ENDPOINT",
    "GENERIC_NOT_FOUND",
    "NewsForwardRequest",
    "router",
    "received_payload",
    "compare_payload",
]
