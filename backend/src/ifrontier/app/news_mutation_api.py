"""Player-facing routes for intelligence mutation, patch inspection and chains.

Mounted by ``app.main`` in addition to the legacy ``/news/*`` routes.  The
legacy ``/news/variants/mutate`` and parent-linked ``/news/variants/emit``
handlers should delegate to the same service so there is exactly one billing /
permission implementation.

Authentication: the acting player is always the token owner when session
tokens are required; otherwise the request's actor/editor/player id is used
(tests only).  Errors are generic and never reveal hidden parent text, hidden
authors, hidden lengths or hidden diff sizes.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ifrontier.app.room_engine import room_manager
from ifrontier.app.ws import hub
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite import idempotency as idem
from ifrontier.infra.sqlite.db import room_id_var, transaction
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services.auth import auth_required, token_from_headers, verify_token
from ifrontier.services.news import NewsService
from ifrontier.services.news_mutation import (
    NewsMutationError,
    NewsMutationService,
    emit_variant_authorized,
)
from ifrontier.services.news_mutation_claims import ClaimValidationError
from ifrontier.services.news_patch import PatchValidationError

_log = logging.getLogger(__name__)
router = APIRouter()

_IDEMPOTENT_REPLAYED_HEADER = "Idempotent-Replayed"
_MUTATE_ENDPOINT = "POST /news/mutations/commit"
_EMIT_ENDPOINT = "POST /news/mutations/emit"
_INSPECT_ENDPOINT = "POST /news/patches/commit"


def _get_news_service() -> NewsService:
    room_id = room_id_var.get()
    engine = room_manager.get_room_engine(room_id)
    if engine and getattr(engine, "news_service", None):
        return engine.news_service
    return NewsService(SqliteEventStore())


def _resolve_actor(request: Optional[Request], fallback: Any) -> str:
    token = token_from_headers(dict(request.headers)) if request is not None else None
    if token:
        actor = verify_token(token, room_id_var.get())
        if actor:
            return str(actor).strip().lower()
    if auth_required():
        raise HTTPException(status_code=401, detail="valid player token required")
    actor = str(fallback or "").strip().lower()
    if not actor:
        raise HTTPException(status_code=400, detail="actor is required")
    return actor


def _error_detail(exc: Exception) -> str:
    if isinstance(exc, NewsMutationError):
        return exc.detail
    if isinstance(exc, (ClaimValidationError, PatchValidationError)):
        return str(exc)
    return str(exc)


def _assert_can_act(actor: str) -> None:
    try:
        from ifrontier.app.api import assert_player_can_act
    except Exception:  # pragma: no cover - router used without the legacy app
        return
    assert_player_can_act(actor)


def _replay_response(replay: idem.Replay) -> JSONResponse:
    return JSONResponse(
        status_code=int(replay.status_code),
        content=replay.body,
        headers={_IDEMPOTENT_REPLAYED_HEADER: "true"},
    )


def _idempotency_key(request: Optional[Request], payload: Dict[str, Any]) -> Optional[str]:
    header_value = request.headers.get("idempotency-key") if request is not None else None
    try:
        return idem.resolve_request_key(header_value, payload.get("request_id"))
    except idem.IdempotencyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def _peek_replay(
    request: Optional[Request], *, endpoint: str, actor: str, payload: Dict[str, Any]
) -> Optional[JSONResponse]:
    key = _idempotency_key(request, payload)
    if key is None:
        return None
    try:
        replay = idem.peek(endpoint=endpoint, actor=actor, request_key=key, payload=payload)
    except idem.IdempotencyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return _replay_response(replay) if replay is not None else None


async def _run_commit(
    request: Optional[Request],
    *,
    endpoint: str,
    actor: str,
    payload: Dict[str, Any],
    fn,
    events_from=None,
):
    """Run a keyed/idempotent business commit atomically.

    Idempotency replay precedes bankruptcy/authorization refusals just like
    the legacy routes.  WebSocket fan-out happens only after the commit and
    never on a replayed request.
    """
    replayed = _peek_replay(request, endpoint=endpoint, actor=actor, payload=payload)
    if replayed is not None:
        return replayed
    try:
        _assert_can_act(actor)
    except HTTPException:
        try:
            replayed = _peek_replay(request, endpoint=endpoint, actor=actor, payload=payload)
        except HTTPException:
            replayed = None
        if replayed is not None:
            return replayed
        raise
    key = _idempotency_key(request, payload)
    try:
        guard = idem.start(endpoint=endpoint, actor=actor, request_key=key, payload=payload)
    except idem.IdempotencyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    try:
        if guard.replay is not None:
            return _replay_response(guard.replay)
        events: list = []
        try:
            with transaction():
                response = fn()
                if events_from is not None:
                    events = list(events_from(response) or [])
                guard.finalize(response)
        except idem.IdempotencyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except (NewsMutationError, ClaimValidationError, PatchValidationError, ValueError) as exc:
            status = exc.status_code if isinstance(exc, NewsMutationError) else 400
            raise HTTPException(status_code=status, detail=_error_detail(exc)) from exc
        guard.mark_committed()
        for event in events:
            await hub.broadcast_many(["events", str(event.event_type)], event.model_dump())
        return response
    finally:
        guard.close()


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class MutationQuoteRequest(BaseModel):
    parent_variant_id: str
    editor_id: str
    new_text: str
    visible_claim: Optional[Dict[str, Any]] = None
    request_id: Optional[str] = None


class MutationCommitRequest(BaseModel):
    editor_id: str
    new_text: str
    parent_variant_id: Optional[str] = None
    quote_id: Optional[str] = None
    visible_claim: Optional[Dict[str, Any]] = None
    max_spend_cash: Optional[float] = None
    correlation_id: Optional[UUID] = None
    request_id: Optional[str] = None


class EmitVariantRequest(BaseModel):
    card_id: str
    author_id: str
    text: str
    parent_variant_id: Optional[str] = None
    visible_claim: Optional[Dict[str, Any]] = None
    max_spend_cash: Optional[float] = None
    correlation_id: Optional[UUID] = None
    request_id: Optional[str] = None


class InspectionQuoteRequest(BaseModel):
    variant_id: str
    player_id: str
    layer: int = 1
    window_start: int
    window_length: int
    request_id: Optional[str] = None


class InspectionCommitRequest(BaseModel):
    variant_id: str
    player_id: str
    layer: int = 1
    window_start: int
    window_length: int
    quote_id: Optional[str] = None
    max_spend_cash: Optional[float] = None
    request_id: Optional[str] = None


# ---------------------------------------------------------------------------
# Mutation routes
# ---------------------------------------------------------------------------


@router.post("/news/mutations/quote")
async def news_mutation_quote(req: MutationQuoteRequest, request: Request = None) -> Dict[str, Any]:
    actor = _resolve_actor(request, req.editor_id)
    try:
        return NewsMutationService(_get_news_service()).quote_mutation(
            parent_variant_id=req.parent_variant_id,
            editor_id=actor,
            new_text=req.new_text,
            visible_claim=req.visible_claim,
        )
    except (NewsMutationError, ClaimValidationError, PatchValidationError, ValueError) as exc:
        status = exc.status_code if isinstance(exc, NewsMutationError) else 400
        raise HTTPException(status_code=status, detail=_error_detail(exc)) from exc


@router.post("/news/mutations/commit")
async def news_mutation_commit(req: MutationCommitRequest, request: Request = None):
    actor = _resolve_actor(request, req.editor_id)
    payload = req.model_dump(mode="json")
    service = NewsMutationService(_get_news_service())

    def _run() -> Dict[str, Any]:
        outcome = service.commit_mutation(
            editor_id=actor,
            new_text=req.new_text,
            parent_variant_id=req.parent_variant_id,
            quote_id=req.quote_id,
            visible_claim=req.visible_claim,
            max_spend_cash=req.max_spend_cash,
            correlation_id=req.correlation_id,
        )
        response = outcome.public()
        response["_event"] = outcome.event_json
        return response

    def _events(response: Dict[str, Any]):
        event = response.pop("_event", None)
        return [event] if event is not None else []

    return await _run_commit(
        request,
        endpoint=_MUTATE_ENDPOINT,
        actor=actor,
        payload=payload,
        fn=_run,
        events_from=_events,
    )


@router.post("/news/mutations/emit")
async def news_mutation_emit(req: EmitVariantRequest, request: Request = None):
    actor = _resolve_actor(request, req.author_id)
    payload = req.model_dump(mode="json")

    def _run() -> Dict[str, Any]:
        result = emit_variant_authorized(
            _get_news_service(),
            card_id=req.card_id,
            author_id=actor,
            text=req.text,
            parent_variant_id=req.parent_variant_id,
            visible_claim=req.visible_claim,
            correlation_id=req.correlation_id,
            max_spend_cash=req.max_spend_cash,
        )
        event_json = result.pop("event_json", None)
        if event_json is not None:
            result["_event"] = event_json
        return result

    def _events(response: Dict[str, Any]):
        event = response.pop("_event", None)
        return [event] if event is not None else []

    return await _run_commit(
        request,
        endpoint=_EMIT_ENDPOINT,
        actor=actor,
        payload=payload,
        fn=_run,
        events_from=_events,
    )


# ---------------------------------------------------------------------------
# Version read routes
# ---------------------------------------------------------------------------


@router.get("/news/mutations/versions/{variant_id}")
async def news_mutation_version_detail(variant_id: str, player_id: str, request: Request = None) -> Dict[str, Any]:
    actor = _resolve_actor(request, player_id)
    try:
        return NewsMutationService(_get_news_service()).version_detail(
            variant_id=variant_id, player_id=actor
        )
    except (NewsMutationError, ValueError) as exc:
        status = exc.status_code if isinstance(exc, NewsMutationError) else 400
        raise HTTPException(status_code=status, detail=_error_detail(exc)) from exc


@router.get("/news/mutations/versions/{variant_id}/chain")
async def news_mutation_version_chain(variant_id: str, player_id: str, request: Request = None) -> Dict[str, Any]:
    actor = _resolve_actor(request, player_id)
    try:
        return NewsMutationService(_get_news_service()).version_chain(
            variant_id=variant_id, player_id=actor
        )
    except (NewsMutationError, ValueError) as exc:
        status = exc.status_code if isinstance(exc, NewsMutationError) else 400
        raise HTTPException(status_code=status, detail=_error_detail(exc)) from exc


# ---------------------------------------------------------------------------
# Patch inspection routes
# ---------------------------------------------------------------------------


@router.post("/news/patches/quote")
async def news_patch_quote(req: InspectionQuoteRequest, request: Request = None) -> Dict[str, Any]:
    actor = _resolve_actor(request, req.player_id)
    try:
        return NewsMutationService(_get_news_service()).quote_inspection(
            variant_id=req.variant_id,
            player_id=actor,
            layer=req.layer,
            window_start=req.window_start,
            window_length=req.window_length,
        )
    except (NewsMutationError, PatchValidationError, ValueError) as exc:
        status = exc.status_code if isinstance(exc, NewsMutationError) else 400
        raise HTTPException(status_code=status, detail=_error_detail(exc)) from exc


@router.post("/news/patches/commit")
async def news_patch_commit(req: InspectionCommitRequest, request: Request = None):
    actor = _resolve_actor(request, req.player_id)
    payload = req.model_dump(mode="json")
    service = NewsMutationService(_get_news_service())

    def _run() -> Dict[str, Any]:
        # The delayed, no-early-reveal contract is part of a real room's timed
        # path.  Lightweight mutation-only test apps (no RoomEngine/room clock)
        # keep the historical synchronous service contract so legacy billing
        # suites remain meaningful; production rooms always have an engine.
        from ifrontier.infra.sqlite.db import room_id_var
        from ifrontier.app.room_engine import room_manager

        room_id = str(room_id_var.get() or "")
        defer = room_manager.get_room_engine(room_id) is not None
        outcome = service.commit_inspection(
            variant_id=req.variant_id,
            player_id=actor,
            layer=req.layer,
            window_start=req.window_start,
            window_length=req.window_length,
            quote_id=req.quote_id,
            max_spend_cash=req.max_spend_cash,
            defer=defer,
        )
        return outcome.public()

    return await _run_commit(
        request,
        endpoint=_INSPECT_ENDPOINT,
        actor=actor,
        payload=payload,
        fn=_run,
    )


@router.get("/news/patches/inspections/{inspection_id}")
async def news_patch_inspection_result(
    inspection_id: str,
    request: Request = None,
    player_id: Optional[str] = None,
) -> Any:
    """Idempotent result query for a delayed inspection.

    Before the completion task runs, only a pending envelope (status/ready_at/
    cost, no text/differences/digest) is returned with HTTP 202.  Once ready,
    the same immutable result is returned without charging again.
    """
    from ifrontier.infra.sqlite import news_mutation as mut_db
    from ifrontier.services.news_mutation_core import _player_key

    actor = _resolve_actor(request, player_id)
    row = mut_db.get_inspection_by_id(str(inspection_id))
    if row is None or str(row.get("account_id") or "") != _player_key(actor):
        raise HTTPException(status_code=404, detail="inspection not found")
    status = str(row.get("status") or "READY").upper()
    if status == "PENDING":
        return JSONResponse(
            status_code=202,
            content={
                "inspection_id": str(row.get("inspection_id") or ""),
                "variant_id": str(row.get("variant_id") or ""),
                "layer": int(row.get("layer") or 0),
                "window": {
                    "start": int(row.get("window_start") or 0),
                    "length": int(row.get("window_length") or 0),
                },
                "status": "PENDING",
                "ready_at": row.get("ready_at"),
                "units_charged": int(row.get("units_charged") or 0),
                "cost_cents": int(row.get("cost_cents") or 0),
            },
        )
    if status == "FAILED":
        raise HTTPException(status_code=409, detail="inspection unavailable")
    result = row.get("result") if isinstance(row.get("result"), dict) else {}
    payload = dict(result or {})
    payload.update(
        {
            "inspection_id": str(row.get("inspection_id") or ""),
            "variant_id": str(row.get("variant_id") or ""),
            "layer": int(row.get("layer") or 0),
            "window": payload.get("window")
            or {
                "start": int(row.get("window_start") or 0),
                "length": int(row.get("window_length") or 0),
            },
            "status": "READY",
            "ready_at": row.get("ready_at"),
            "replayed": True,
            "units_charged": int(row.get("units_charged") or 0),
            "cost_cents": int(row.get("cost_cents") or 0),
            "quote_id": row.get("quote_id"),
        }
    )
    return payload
