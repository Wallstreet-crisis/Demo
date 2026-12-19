"""Player-facing M3 cash promotion and suppression routes.

Registered by Lead in ``app.main``.  Authentication mirrors the mutation
routes: the acting player is derived from the signed session token, body
identity fields are only fallbacks for unauthenticated unit tests and are
checked against the token when present by ``app.authz`` plus ``_resolve_actor``.
The legacy operator routes ``/news/propagate`` and ``/news/suppress`` are not
mounted here and keep their existing behaviour.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ifrontier.infra.sqlite import idempotency as idem
from ifrontier.infra.sqlite import news_economy as econ_db
from ifrontier.infra.sqlite.db import room_id_var
from ifrontier.infra.sqlite.news_economy import NewsEconomyError
from ifrontier.services import news_promotion, news_suppression
from ifrontier.services.auth import (
    auth_required,
    same_actor,
    token_from_headers,
    verify_token,
)

router = APIRouter()
_REPLAYED_HEADER = "Idempotent-Replayed"


def _resolve_actor(request: Optional[Request], fallback: Any) -> str:
    token = token_from_headers(dict(request.headers)) if request is not None else None
    token_actor: Optional[str] = None
    if token:
        verified = verify_token(token, room_id_var.get())
        if verified:
            token_actor = str(verified).strip().lower()
    body_actor = str(fallback or "").strip().lower()
    if token_actor is not None:
        if body_actor and not same_actor(token_actor, body_actor):
            raise HTTPException(status_code=403, detail="request actor does not match authenticated player")
        return token_actor
    if auth_required():
        raise HTTPException(status_code=401, detail="valid player token required")
    if not body_actor:
        raise HTTPException(status_code=400, detail="actor is required")
    return body_actor


def _request_key(request: Optional[Request], payload: Dict[str, Any]) -> Optional[str]:
    header_value = request.headers.get("idempotency-key") if request is not None else None
    try:
        return idem.resolve_request_key(header_value, payload.get("request_id"))
    except idem.IdempotencyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def _assert_can_act(actor: str) -> None:
    try:
        from ifrontier.app.api import assert_player_can_act
    except Exception:  # pragma: no cover - router used without the legacy app
        return
    assert_player_can_act(actor)


def _raise_http(exc: NewsEconomyError) -> None:
    raise HTTPException(status_code=int(exc.status_code), detail=str(exc.detail)) from exc


def _with_replay_header(result: Dict[str, Any]) -> Any:
    if result.get("replayed"):
        headers = {_REPLAYED_HEADER: "true"}
        return JSONResponse(status_code=200, content=result, headers=headers)
    return result


def _maybe_assert_can_act(actor: str, request_key: Optional[str]) -> None:
    """Replay (or key conflict) must not be blocked by a later bankruptcy guard."""
    if request_key:
        try:
            econ_db.ensure_schema()
            if econ_db.get_request_row(request_key) is not None:
                return
        except Exception:
            pass
    _assert_can_act(actor)


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class PromotionQuoteRequest(BaseModel):
    variant_id: str
    from_actor_id: Optional[str] = None
    actor_id: Optional[str] = None
    audience: Any = None
    recipient_ids: Optional[List[str]] = None
    limit: Optional[int] = None
    request_id: Optional[str] = None


class PromotionAcceptRequest(BaseModel):
    variant_id: str
    from_actor_id: Optional[str] = None
    actor_id: Optional[str] = None
    audience: Any = None
    recipient_ids: Optional[List[str]] = None
    limit: Optional[int] = None
    quote_id: Optional[str] = None
    max_spend_cash: Optional[float] = None
    correlation_id: Optional[UUID] = None
    request_id: Optional[str] = None


class SuppressionQuoteRequest(BaseModel):
    buyer_id: Optional[str] = None
    actor_id: Optional[str] = None
    scope: Optional[str] = None
    target_variant_id: Optional[str] = None
    source_group: Optional[str] = None
    budget_cash: Optional[float] = None
    ttl_seconds: Optional[float] = None
    expires_at: Optional[str] = None
    request_id: Optional[str] = None


class SuppressionAcceptRequest(SuppressionQuoteRequest):
    quote_id: Optional[str] = None
    correlation_id: Optional[UUID] = None


# ---------------------------------------------------------------------------
# Promotion routes
# ---------------------------------------------------------------------------


@router.post("/news/economy/promotions/quote")
async def economy_promotion_quote(req: PromotionQuoteRequest, request: Request = None) -> Dict[str, Any]:
    actor = _resolve_actor(request, req.from_actor_id or req.actor_id)
    try:
        return news_promotion.quote_promotion(
            req.variant_id,
            actor,
            audience=req.audience,
            recipient_ids=req.recipient_ids,
            limit=req.limit,
            request_key=_request_key(request, req.model_dump(mode="json")),
        )
    except NewsEconomyError as exc:
        _raise_http(exc)


@router.post("/news/economy/promotions")
async def economy_promotion_accept(req: PromotionAcceptRequest, request: Request = None) -> Any:
    actor = _resolve_actor(request, req.from_actor_id or req.actor_id)
    payload = req.model_dump(mode="json")
    key = _request_key(request, payload)
    _maybe_assert_can_act(actor, key)
    try:
        result = news_promotion.accept_promotion(
            req.variant_id,
            actor,
            audience=req.audience,
            recipient_ids=req.recipient_ids,
            limit=req.limit,
            quote_id=req.quote_id,
            max_spend_cash=req.max_spend_cash,
            request_key=key,
            correlation_id=req.correlation_id,
        )
    except NewsEconomyError as exc:
        _raise_http(exc)
    return _with_replay_header(result)


@router.get("/news/economy/promotions/{promotion_id}")
async def economy_promotion_get(
    promotion_id: str, request: Request = None, player_id: Optional[str] = None
) -> Dict[str, Any]:
    actor = _resolve_actor(request, player_id)
    try:
        return news_promotion.get_promotion(promotion_id, actor_id=actor)
    except NewsEconomyError as exc:
        _raise_http(exc)


# ---------------------------------------------------------------------------
# Suppression routes
# ---------------------------------------------------------------------------


@router.post("/news/economy/suppressions/quote")
async def economy_suppression_quote(req: SuppressionQuoteRequest, request: Request = None) -> Dict[str, Any]:
    actor = _resolve_actor(request, req.buyer_id or req.actor_id)
    try:
        return news_suppression.quote_suppression(
            actor,
            scope=req.scope,
            target_variant_id=req.target_variant_id,
            source_group=req.source_group,
            budget_cash=req.budget_cash,
            ttl_seconds=req.ttl_seconds,
            expires_at=req.expires_at,
            request_key=_request_key(request, req.model_dump(mode="json")),
        )
    except NewsEconomyError as exc:
        _raise_http(exc)


@router.post("/news/economy/suppressions")
async def economy_suppression_accept(req: SuppressionAcceptRequest, request: Request = None) -> Any:
    actor = _resolve_actor(request, req.buyer_id or req.actor_id)
    payload = req.model_dump(mode="json")
    key = _request_key(request, payload)
    _maybe_assert_can_act(actor, key)
    try:
        result = news_suppression.accept_suppression(
            actor,
            scope=req.scope,
            target_variant_id=req.target_variant_id,
            source_group=req.source_group,
            budget_cash=req.budget_cash,
            ttl_seconds=req.ttl_seconds,
            expires_at=req.expires_at,
            quote_id=req.quote_id,
            request_key=key,
            correlation_id=req.correlation_id,
        )
    except NewsEconomyError as exc:
        _raise_http(exc)
    return _with_replay_header(result)


@router.get("/news/economy/suppressions/{suppression_id}")
async def economy_suppression_get(
    suppression_id: str, request: Request = None, player_id: Optional[str] = None
) -> Dict[str, Any]:
    actor = _resolve_actor(request, player_id)
    try:
        return news_suppression.get_suppression(suppression_id, actor_id=actor)
    except NewsEconomyError as exc:
        _raise_http(exc)
