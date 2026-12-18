"""Player-facing black-market and intelligence-inventory routes (P1.4/P1.5).

Thin HTTP layer over :class:`NewsMarketService` and
:class:`NewsInventoryService`:

* every route derives the acting player from the verified room session token
  (never from a body/query identity), even when the global auth switch is off;
* writes require a stable ``request_key`` (body) or ``Idempotency-Key`` header
  and run through the shared idempotency guard + one DB transaction;
* reads use the room economic clock; no client time override is accepted;
* errors map to short machine-coded details without paths/tracebacks.

Integration points for the lead:

* ``main.py``: ``app.include_router(market_inventory_router)``;
* legacy ``api.py`` routes may call :func:`market_catalog_for_room` and
  :func:`market_purchase_for_room` (server quote + purchase; legacy
  ``price_cash`` is only a budget cap and never the transacted price).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Mapping, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ifrontier.app.information_support import (
    prepare_read,
    prepare_write,
    parse_model,
    raw_json_body,
    run_write,
)
from ifrontier.infra.sqlite import idempotency as idem
from ifrontier.infra.sqlite import news_market as market_db
from ifrontier.infra.sqlite.db import room_id_var, transaction
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services.auth import (
    auth_required,
    same_actor,
    token_from_headers,
    verify_token,
)
from ifrontier.services.news import NewsService
from ifrontier.services.news_inventory import NewsInventoryService
from ifrontier.services.news_market import (
    MarketError,
    NewsMarketService,
    norm_actor,
    now_dt,
)

_log = logging.getLogger(__name__)

router = APIRouter()

PURCHASE_ENDPOINT = "POST /news/market/purchase"

# Fields an old client might send to pick content/price.  The new route refuses
# them instead of silently ignoring: the quote alone defines the item.
_CONTENT_OVERRIDE_FIELDS = frozenset(
    {
        "initial_text",
        "truth_payload",
        "image_uri",
        "image_anchor_id",
        "tags",
        "text",
        "content",
        "text_template",
        "description",
        "blueprint_id",
        "delivery_mode",
        "trigger_mode",
        "stock_total",
        "price_version",
        "audience",
        "rights",
        "intervention_kind",
        "source",
        "vault",
        # Trusted world-action configuration may only be authored in the
        # server-owned offer content; a purchase request can never set it.
        "world_action",
        "fact_key",
        "occurred_fact_key",
        "aftermath_fact_key",
        "fact_prefix",
        "fact_kind",
        "template_key",
        "participants",
        "subject",
        "scope",
        "attributes",
        "aftermath_of",
        "card_id",
        "candidate_id",
        "premises",
        "publication",
        "instance_id",
        "world_effect",
        "simulated",
        "executed",
        "effect_ref",
        "occurred_at",
        "world_event_id",
    }
)

#: Fields a consume request may never supply: the player only names the
#: already-declared intervention kind via ``action``.  Fact keys, plot cards,
#: participants and any trusted configuration are server-authored offer data.
_WORLD_ACTION_OVERRIDE_FIELDS = frozenset(
    {
        "world_action",
        "fact_key",
        "occurred_fact_key",
        "aftermath_fact_key",
        "fact_prefix",
        "fact_kind",
        "template_key",
        "participants",
        "subject",
        "scope",
        "attributes",
        "aftermath_of",
        "card_id",
        "candidate_id",
        "premises",
        "publication",
        "instance_id",
        "offer_id",
        "variant_id",
        "credential_id",
        "intervention_kind",
        "world_effect",
        "simulated",
        "executed",
        "effect_ref",
        "occurred_at",
        "executed_at",
        "recorded_at",
        "world_event_id",
        "target_instance_id",
    }
)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class MarketPurchaseRequest(BaseModel):
    offer_id: str
    expected_price_cash: float | None = None
    expected_price_version: int | None = None
    max_price_cash: float | None = None
    # Legacy field: only a maximum acceptable budget, never the transacted price.
    price_cash: float | None = None
    symbols: List[str] = Field(default_factory=list)
    accept_auto_chain: bool = False
    buyer_user_id: str | None = None
    correlation_id: UUID | None = None
    request_key: str | None = None


class MarketRepriceRequest(BaseModel):
    new_price_cash: float
    valid_seconds: int | None = None
    request_key: str | None = None


class InventoryActivateRequest(BaseModel):
    text: str | None = None
    request_key: str | None = None


class InventoryTransferRequest(BaseModel):
    to_user_id: str
    price_cash: float = 0.0
    request_key: str | None = None


class InventoryDestroyRequest(BaseModel):
    reason: str | None = None
    request_key: str | None = None


class InventoryConsumeRequest(BaseModel):
    action: str | None = None
    request_key: str | None = None


class InventoryDiscloseRequest(BaseModel):
    scope: str = "PUBLIC"
    reader_ids: List[str] = Field(default_factory=list)
    request_key: str | None = None


# ---------------------------------------------------------------------------
# Room-scoped services and error mapping
# ---------------------------------------------------------------------------


def _get_news_service() -> NewsService:
    from ifrontier.app.room_engine import room_manager

    room = room_id_var.get()
    engine = room_manager.get_room_engine(room)
    if engine is not None and getattr(engine, "news_service", None) is not None:
        return engine.news_service
    return NewsService(SqliteEventStore())


def _services() -> tuple[NewsMarketService, NewsInventoryService]:
    from ifrontier.app.room_engine import room_manager

    room = room_id_var.get()
    engine = room_manager.get_room_engine(room)
    news = _get_news_service()
    event_store = getattr(engine, "event_store", None) if engine is not None else None
    chain_starter = None
    tick_engine = getattr(engine, "news_tick_engine", None) if engine is not None else None
    if tick_engine is not None and callable(getattr(tick_engine, "start_chain", None)):
        chain_starter = tick_engine.start_chain
    world_hook = getattr(engine, "world_intervention_hook", None) if engine is not None else None
    market = NewsMarketService(news, event_store=event_store, chain_starter=chain_starter)
    inventory = NewsInventoryService(news, event_store=event_store, world_hook=world_hook)
    return market, inventory


def _ensure_schema() -> None:
    market_db.ensure_news_market_schema()


def _ensure_world_action_schema() -> None:
    """Prepare the additive world facts/plot tables before a consume write.

    This runs before ``run_write`` opens its transaction.  If the tables are
    still missing (e.g. an unmigrated room), the executor raises an explicit
    ``WORLD_ACTION_SCHEMA_NOT_READY`` (503) and the transaction rolls back
    instead of attempting DDL inside the write boundary.
    """
    try:
        from ifrontier.services import world_intervention

        world_intervention.prepare_schema()
    except Exception:  # pragma: no cover - surfaced explicitly by consume
        _log.warning("world-action schema preparation failed", exc_info=True)


def _http_error(exc: MarketError) -> HTTPException:
    return HTTPException(status_code=int(exc.status_code), detail=exc.detail())


def resolve_store_source() -> tuple[str, list[Any], Optional[str]]:
    """Resolve room/scenario store configuration using the existing resolver.

    Imported lazily so this module never imports ``app.api`` at import time
    (the api module itself may import the legacy adapters below).
    """
    try:
        from ifrontier.app import api as api_module
    except Exception:
        return "blueprint", [], None
    resolver = getattr(api_module, "_resolve_active_news_store_items", None)
    if not callable(resolver):
        return "blueprint", [], None
    try:
        source, items, scenario_id = resolver()
    except Exception:
        return "blueprint", [], None
    return str(source or "blueprint"), list(items or []), scenario_id


async def _broadcast(events: List[Any]) -> None:
    if not events:
        return
    try:
        from ifrontier.app.ws import hub
    except Exception:
        return
    for event in events:
        try:
            payload = event.model_dump() if hasattr(event, "model_dump") else dict(event)
            event_type = getattr(event, "event_type", None) or payload.get("event_type") or "events"
            await hub.broadcast_many(["events", str(event_type)], payload)
        except Exception:  # pragma: no cover - WS fan-out is best effort after commit
            _log.exception("market/inventory event broadcast failed")


# ---------------------------------------------------------------------------
# Market: catalog, purchase, admin reprice
# ---------------------------------------------------------------------------


@router.get("/news/market/catalog")
async def market_catalog(request: Request, force_refresh: bool = False) -> Dict[str, Any]:
    actor = prepare_read(request)
    _ensure_schema()
    source, items, scenario_id = resolve_store_source()
    market, _inventory = _services()
    try:
        return market.list_catalog(
            actor,
            source=source,
            config_items=items,
            scenario_id=scenario_id,
            force_refresh=bool(force_refresh),
        )
    except MarketError as exc:
        raise _http_error(exc) from exc


@router.post("/news/market/purchase")
async def market_purchase(request: Request, raw: Dict[str, Any] = Depends(raw_json_body)) -> Any:
    actor = prepare_write(request, raw, extra_forbidden=_CONTENT_OVERRIDE_FIELDS)
    req = parse_model(MarketPurchaseRequest, raw)
    _ensure_schema()
    sink: List[Any] = []

    def _run(now: Any, key: str) -> Dict[str, Any]:
        market, _inventory = _services()
        try:
            return market.purchase(
                actor=actor,
                offer_id=req.offer_id,
                expected_price_cash=req.expected_price_cash,
                expected_price_version=req.expected_price_version,
                max_price_cash=req.max_price_cash,
                price_cash=req.price_cash,
                symbols=req.symbols,
                accept_auto_chain=bool(req.accept_auto_chain),
                correlation_id=req.correlation_id,
                request_key=key,
                broadcast_sink=sink,
                now=now,
            )
        except MarketError as exc:
            raise _http_error(exc) from exc

    result = run_write(
        request=request,
        actor=actor,
        endpoint=PURCHASE_ENDPOINT,
        payload=raw,
        required_schema=(),
        fn=_run,
    )
    if not isinstance(result, JSONResponse):
        await _broadcast(sink)
    return result


@router.post("/studio/news/market/offers/{offer_id}/reprice")
async def studio_market_reprice(
    offer_id: str, request: Request, raw: Dict[str, Any] = Depends(raw_json_body)
) -> Any:
    """Admin-only reprice: supersedes the old quote and creates the next version."""
    req = parse_model(MarketRepriceRequest, raw)
    _ensure_schema()
    endpoint = f"POST /studio/news/market/offers/{offer_id}/reprice"

    def _run(now: Any, key: str) -> Dict[str, Any]:
        market, _inventory = _services()
        try:
            return market.reprice_offer(
                offer_id,
                req.new_price_cash,
                valid_seconds=int(req.valid_seconds or 3600),
                now=now,
            )
        except MarketError as exc:
            raise _http_error(exc) from exc

    return run_write(
        request=request,
        actor="admin:market",
        endpoint=endpoint,
        payload=raw,
        required_schema=(),
        fn=_run,
    )


# ---------------------------------------------------------------------------
# Inventory: read
# ---------------------------------------------------------------------------


@router.get("/news/inventory")
async def inventory_list(
    request: Request, status: str | None = None, include_history: bool = False
) -> Dict[str, Any]:
    actor = prepare_read(request)
    _ensure_schema()
    _market, inventory = _services()
    try:
        return inventory.list_holdings(actor, status=status, include_history=bool(include_history))
    except MarketError as exc:
        raise _http_error(exc) from exc


@router.get("/news/inventory/history")
async def inventory_history(request: Request) -> Dict[str, Any]:
    actor = prepare_read(request)
    _ensure_schema()
    _market, inventory = _services()
    try:
        return inventory.list_history(actor)
    except MarketError as exc:
        raise _http_error(exc) from exc


@router.get("/news/inventory/receipts/{receipt_id}")
async def inventory_receipt(receipt_id: str, request: Request) -> Dict[str, Any]:
    actor = prepare_read(request)
    _ensure_schema()
    _market, inventory = _services()
    try:
        return inventory.get_receipt(actor, receipt_id)
    except MarketError as exc:
        raise _http_error(exc) from exc


@router.get("/news/inventory/{instance_id}/events")
async def inventory_instance_events(instance_id: str, request: Request) -> Dict[str, Any]:
    actor = prepare_read(request)
    _ensure_schema()
    _market, inventory = _services()
    try:
        return inventory.list_instance_events(actor, instance_id)
    except MarketError as exc:
        raise _http_error(exc) from exc


@router.get("/news/inventory/{instance_id}/verify")
async def inventory_instance_verify(instance_id: str, request: Request) -> Dict[str, Any]:
    actor = prepare_read(request)
    _ensure_schema()
    _market, inventory = _services()
    try:
        return inventory.verify(actor, instance_id)
    except MarketError as exc:
        raise _http_error(exc) from exc


@router.get("/news/inventory/{instance_id}")
async def inventory_instance(instance_id: str, request: Request) -> Dict[str, Any]:
    actor = prepare_read(request)
    _ensure_schema()
    _market, inventory = _services()
    try:
        return inventory.get_instance(actor, instance_id)
    except MarketError as exc:
        raise _http_error(exc) from exc


# ---------------------------------------------------------------------------
# Inventory: writes
# ---------------------------------------------------------------------------


@router.post("/news/inventory/{instance_id}/activate")
async def inventory_activate(
    instance_id: str, request: Request, raw: Dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = prepare_write(request, raw)
    req = parse_model(InventoryActivateRequest, raw)
    _ensure_schema()
    sink: List[Any] = []

    def _run(now: Any, key: str) -> Dict[str, Any]:
        _market, inventory = _services()
        try:
            return inventory.activate(
                actor,
                instance_id,
                text=req.text,
                request_key=key,
                broadcast_sink=sink,
                now=now,
            )
        except MarketError as exc:
            raise _http_error(exc) from exc

    result = run_write(
        request=request,
        actor=actor,
        endpoint=f"POST /news/inventory/{instance_id}/activate",
        payload=raw,
        required_schema=(),
        fn=_run,
    )
    if not isinstance(result, JSONResponse):
        await _broadcast(sink)
    return result


@router.post("/news/inventory/{instance_id}/transfer")
async def inventory_transfer(
    instance_id: str, request: Request, raw: Dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = prepare_write(request, raw)
    req = parse_model(InventoryTransferRequest, raw)
    _ensure_schema()
    sink: List[Any] = []

    def _run(now: Any, key: str) -> Dict[str, Any]:
        _market, inventory = _services()
        try:
            return inventory.transfer(
                actor,
                instance_id,
                req.to_user_id,
                price_cash=req.price_cash,
                request_key=key,
                broadcast_sink=sink,
                now=now,
            )
        except MarketError as exc:
            raise _http_error(exc) from exc

    result = run_write(
        request=request,
        actor=actor,
        endpoint=f"POST /news/inventory/{instance_id}/transfer",
        payload=raw,
        required_schema=(),
        fn=_run,
    )
    if not isinstance(result, JSONResponse):
        await _broadcast(sink)
    return result


@router.post("/news/inventory/{instance_id}/destroy")
async def inventory_destroy(
    instance_id: str, request: Request, raw: Dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = prepare_write(request, raw)
    req = parse_model(InventoryDestroyRequest, raw)
    _ensure_schema()

    def _run(now: Any, key: str) -> Dict[str, Any]:
        _market, inventory = _services()
        try:
            return inventory.destroy(
                actor,
                instance_id,
                reason=req.reason,
                request_key=key,
                now=now,
            )
        except MarketError as exc:
            raise _http_error(exc) from exc

    return run_write(
        request=request,
        actor=actor,
        endpoint=f"POST /news/inventory/{instance_id}/destroy",
        payload=raw,
        required_schema=(),
        fn=_run,
    )


@router.post("/news/inventory/{instance_id}/consume")
async def inventory_consume(
    instance_id: str, request: Request, raw: Dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = prepare_write(request, raw, extra_forbidden=_WORLD_ACTION_OVERRIDE_FIELDS)
    req = parse_model(InventoryConsumeRequest, raw)
    _ensure_schema()
    _ensure_world_action_schema()

    def _run(now: Any, key: str) -> Dict[str, Any]:
        _market, inventory = _services()
        try:
            return inventory.consume_intervention(
                actor,
                instance_id,
                action=req.action,
                request_key=key,
                now=now,
            )
        except MarketError as exc:
            raise _http_error(exc) from exc

    return run_write(
        request=request,
        actor=actor,
        endpoint=f"POST /news/inventory/{instance_id}/consume",
        payload=raw,
        required_schema=(),
        fn=_run,
    )


@router.post("/news/inventory/{instance_id}/disclose")
async def inventory_disclose(
    instance_id: str, request: Request, raw: Dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = prepare_write(request, raw)
    req = parse_model(InventoryDiscloseRequest, raw)
    _ensure_schema()

    def _run(now: Any, key: str) -> Dict[str, Any]:
        _market, inventory = _services()
        try:
            return inventory.disclose(
                actor,
                instance_id,
                scope=req.scope,
                reader_ids=req.reader_ids,
                request_key=key,
                now=now,
            )
        except MarketError as exc:
            raise _http_error(exc) from exc

    return run_write(
        request=request,
        actor=actor,
        endpoint=f"POST /news/inventory/{instance_id}/disclose",
        payload=raw,
        required_schema=(),
        fn=_run,
    )


# ---------------------------------------------------------------------------
# Thin legacy adapters for app/api.py
# ---------------------------------------------------------------------------


def market_catalog_for_room(actor: str, *, force_refresh: bool = False) -> Dict[str, Any]:
    """Legacy ``/news/store/catalog`` adapter.

    Returns the new offer list (each item also carries the old catalog field
    names such as ``price_cash``, ``trigger_mode``, ``symbol`` and
    ``chain_kind``).  The caller must derive ``actor`` from the verified token,
    not from an untrusted ``user_id`` query.
    """
    _ensure_schema()
    source, items, scenario_id = resolve_store_source()
    market, _inventory = _services()
    return market.list_catalog(
        norm_actor(actor),
        source=source,
        config_items=items,
        scenario_id=scenario_id,
        force_refresh=bool(force_refresh),
    )


def market_purchase_for_room(
    actor: str,
    *,
    offer_id: Optional[str] = None,
    kind: Optional[str] = None,
    price_cash: Optional[float] = None,
    max_price_cash: Optional[float] = None,
    expected_price_cash: Optional[float] = None,
    expected_price_version: Optional[int] = None,
    symbols: Optional[List[str]] = None,
    accept_auto_chain: bool = False,
    correlation_id: Optional[UUID] = None,
    request_key: Optional[str] = None,
    broadcast_sink: Optional[List[Any]] = None,
    now: Any = None,
) -> Dict[str, Any]:
    """Legacy ``/news/store/purchase`` adapter.

    ``price_cash`` is forwarded only as a maximum budget; the server quote
    decides the charge.  When only ``kind`` is supplied, the current catalog
    must contain exactly one matching active offer: multiple same-kind quotes
    with different price/content are refused (``AMBIGUOUS_OFFER``) instead of
    silently picking the first one.  AUTO_CHAIN still needs an explicit
    ``accept_auto_chain=True`` from the caller after the quote was displayed.

    The caller keeps its existing idempotency guard/transaction; this adapter
    runs inside it and never commits by itself.
    """
    player = norm_actor(actor)
    _ensure_schema()
    market, _inventory = _services()
    target_offer = offer_id
    if not target_offer:
        if not kind:
            raise MarketError("OFFER_REQUIRED", "offer_id or kind is required", status_code=400)
        source, items, scenario_id = resolve_store_source()
        catalog = market.list_catalog(
            player,
            source=source,
            config_items=items,
            scenario_id=scenario_id,
            force_refresh=False,
            now=now,
        )
        kind_key = str(kind).strip().upper()
        matches = [it for it in catalog["items"] if str(it.get("kind") or "").upper() == kind_key]
        if not matches and source == "blueprint":
            # Legacy clients may buy a blueprint kind that the random shelf did
            # not include.  Quote it server-side at the blueprint price; never
            # at the request price.
            try:
                quoted = market.ensure_blueprint_offer(player, kind_key, now=now)
            except MarketError as exc:
                if exc.code == "OFFER_NOT_FOUND":
                    raise MarketError("UNKNOWN_KIND", f"unknown kind: {kind_key}", status_code=400) from exc
                raise
            matches = [quoted]
        if not matches:
            # Configured stores: refresh once in case the previous quote expired
            # or was sold out, then require a unique match again.
            refreshed = market.list_catalog(
                player,
                source=source,
                config_items=items,
                scenario_id=scenario_id,
                force_refresh=True,
                now=now,
            )
            matches = [it for it in refreshed["items"] if str(it.get("kind") or "").upper() == kind_key]
        if not matches:
            raise MarketError("UNKNOWN_KIND", f"unknown kind: {kind_key}", status_code=400)
        if len(matches) > 1:
            identities = {(float(it.get("price_cash") or 0.0), str(it.get("content_hash") or "")) for it in matches}
            if len(identities) > 1:
                raise MarketError(
                    "AMBIGUOUS_OFFER",
                    f"{len(matches)} active quotes with different price/content match kind {kind_key}; pass offer_id",
                    status_code=409,
                )
        target_offer = str(matches[0]["offer_id"])
    return market.purchase(
        actor=player,
        offer_id=target_offer,
        expected_price_cash=expected_price_cash,
        expected_price_version=expected_price_version,
        max_price_cash=max_price_cash,
        price_cash=price_cash,
        symbols=symbols,
        accept_auto_chain=bool(accept_auto_chain),
        correlation_id=correlation_id,
        request_key=request_key,
        broadcast_sink=broadcast_sink,
        now=now,
    )


# ---------------------------------------------------------------------------
# Ready-to-wire legacy handlers (one-line delegation from app/api.py)
# ---------------------------------------------------------------------------

LEGACY_PURCHASE_ENDPOINT = "POST /news/store/purchase"


def resolve_legacy_actor(request: Any, claimed: Optional[str] = None) -> str:
    """Resolve the legacy route actor: verified token first, trusted body only
    when the compatibility auth switch is off (old tests/dev)."""
    token = token_from_headers(dict(getattr(request, "headers", {}) or {})) if request is not None else None
    if token:
        actor = verify_token(token, room_id_var.get())
        if actor is None:
            raise HTTPException(status_code=401, detail="valid player token required")
        if claimed and not same_actor(actor, claimed):
            raise HTTPException(status_code=403, detail="request actor does not match authenticated player")
        return actor
    if auth_required():
        raise HTTPException(status_code=401, detail="valid player token required")
    actor = norm_actor(claimed)
    if not actor:
        raise HTTPException(status_code=403, detail="PLAYER_UNKNOWN: identity missing")
    return actor


def legacy_store_catalog_payload(
    user_id: Optional[str],
    *,
    request: Any = None,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Legacy ``GET /news/store/catalog`` adapter payload.

    Each item keeps the old ``NewsStoreCatalogItem`` field names plus the new
    ``offer_id``/``shelf_item_id``/``effects`` identity fields.
    """
    actor = resolve_legacy_actor(request, user_id)
    return market_catalog_for_room(actor, force_refresh=bool(force_refresh))


async def legacy_store_purchase_handler(
    req: Any,
    request: Any = None,
    *,
    request_key: Optional[str] = None,
    now: Any = None,
) -> Any:
    """Drop-in body for the old ``POST /news/store/purchase`` handler.

    Preserves the legacy endpoint's idempotency scope, ``request_id``/header
    key carriers, response fields (``kind``/``buyer_user_id``/``card_id``/
    ``variant_id``/``chain_id``) and post-commit WebSocket fan-out.  The
    request ``price_cash`` is only a maximum budget; the server quote decides
    the charge.  ``req`` may be the old Pydantic request model or a mapping
    with the same fields (``offer_id``/``max_price_cash``/``expected_price_cash``/
    ``expected_price_version``/``accept_auto_chain`` optional).
    """
    if isinstance(req, Mapping):
        fields = dict(req)
    elif hasattr(req, "model_dump"):
        fields = req.model_dump(mode="json")
    else:
        fields = {key: getattr(req, key, None) for key in (
            "buyer_user_id", "kind", "offer_id", "price_cash", "max_price_cash",
            "expected_price_cash", "expected_price_version", "symbols",
            "accept_auto_chain", "correlation_id", "request_id", "request_key",
        )}
    actor = resolve_legacy_actor(request, fields.get("buyer_user_id"))
    _ensure_schema()
    header_key: Optional[str] = None
    if request is not None:
        try:
            header_key = idem.normalize_request_key(getattr(request, "headers", {}).get("idempotency-key"))
        except idem.IdempotencyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    body_key = fields.get("request_key") or fields.get("request_id") or request_key
    try:
        key = idem.resolve_request_key(header_key, body_key)
    except idem.IdempotencyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    def _replay_response(replay: Any) -> JSONResponse:
        return JSONResponse(
            status_code=int(replay.status_code),
            content=replay.body,
            headers={"Idempotent-Replayed": "true"},
        )

    if key is not None:
        try:
            early = idem.peek(endpoint=LEGACY_PURCHASE_ENDPOINT, actor=actor, request_key=key, payload=fields)
        except idem.IdempotencyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        if early is not None:
            return _replay_response(early)

    guard = None
    if key is not None:
        try:
            guard = idem.start(endpoint=LEGACY_PURCHASE_ENDPOINT, actor=actor, request_key=key, payload=fields)
        except idem.IdempotencyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        if guard.replay is not None:
            guard.close()
            return _replay_response(guard.replay)

    sink: List[Any] = []
    corr = fields.get("correlation_id")
    if corr is not None and not isinstance(corr, UUID):
        try:
            corr = UUID(str(corr))
        except ValueError:
            corr = None
    response: Dict[str, Any]
    try:
        try:
            with transaction():
                result = market_purchase_for_room(
                    actor,
                    offer_id=fields.get("offer_id"),
                    kind=fields.get("kind"),
                    price_cash=fields.get("price_cash"),
                    max_price_cash=fields.get("max_price_cash"),
                    expected_price_cash=fields.get("expected_price_cash"),
                    expected_price_version=fields.get("expected_price_version"),
                    symbols=list(fields.get("symbols") or []),
                    accept_auto_chain=bool(fields.get("accept_auto_chain", False)),
                    correlation_id=corr,
                    request_key=key,
                    broadcast_sink=sink,
                    now=now,
                )
                response = {
                    "kind": result["kind"],
                    "buyer_user_id": result["buyer_user_id"],
                    "card_id": result.get("card_id"),
                    "variant_id": result.get("variant_id"),
                    "chain_id": result.get("chain_id"),
                }
                if guard is not None:
                    guard.finalize(response)
            if guard is not None:
                guard.mark_committed()
        except MarketError as exc:
            raise HTTPException(status_code=int(exc.status_code), detail=exc.detail()) from exc
        except idem.IdempotencyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except HTTPException:
            raise
        except Exception as exc:  # legacy mapping: business errors were 400
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        if guard is not None:
            guard.close()

    # Preserve legacy WS behaviour: fan out only after commit, and let a
    # broadcast failure surface as a 500 (the business result is already
    # committed and replayable under the same key).
    if sink:
        from ifrontier.app.ws import hub

        for event in sink:
            payload = event.model_dump() if hasattr(event, "model_dump") else dict(event)
            event_type = getattr(event, "event_type", None) or payload.get("event_type") or "events"
            await hub.broadcast_many(["events", str(event_type)], payload)
    return response


def activate_card_holding(
    card_id: str,
    actor: str,
    *,
    text: Optional[str] = None,
    request_key: Optional[str] = None,
    now: Any = None,
) -> Dict[str, Any]:
    """Legacy ``POST /news/cards/{card_id}/activate`` bridge for MANUAL holdings.

    Returns the inventory activation payload (which includes ``variant_id``,
    ``delivery_id``, ``event_id`` and ``correlation_id``).  Callers should pass
    ``text=None`` to use the server-authored content; the old client text is
    not an allowed content override.
    """
    _ensure_schema()
    rows = market_db.list_instances_by_card(str(card_id))
    if not rows:
        raise MarketError("INSTANCE_NOT_FOUND", "no market holding for card", status_code=404)
    player = norm_actor(actor)
    owned = [r for r in rows if norm_actor(r.get("owner_id")) == player]
    chosen = (owned or rows)[-1]
    _market, inventory = _services()
    return inventory.activate(
        player,
        str(chosen["instance_id"]),
        text=text,
        request_key=request_key,
        now=now,
    )


def transfer_card_holding(
    card_id: str,
    actor: str,
    to_user_id: str,
    *,
    price_cash: float = 0.0,
    request_key: Optional[str] = None,
    now: Any = None,
) -> Dict[str, Any]:
    """Legacy ownership-transfer bridge for cards that back an inventory holding."""
    _ensure_schema()
    rows = market_db.list_instances_by_card(str(card_id))
    if not rows:
        raise MarketError("INSTANCE_NOT_FOUND", "no market holding for card", status_code=404)
    player = norm_actor(actor)
    owned = [r for r in rows if norm_actor(r.get("owner_id")) == player]
    if not owned:
        raise MarketError("INSTANCE_NOT_FOUND", "holding not found or not accessible", status_code=404)
    _market, inventory = _services()
    return inventory.transfer(
        player,
        str(owned[-1]["instance_id"]),
        to_user_id,
        price_cash=price_cash,
        request_key=request_key,
        now=now,
    )


__all__ = [
    "LEGACY_PURCHASE_ENDPOINT",
    "PURCHASE_ENDPOINT",
    "_CONTENT_OVERRIDE_FIELDS",
    "activate_card_holding",
    "legacy_store_catalog_payload",
    "legacy_store_purchase_handler",
    "market_catalog_for_room",
    "market_purchase_for_room",
    "resolve_legacy_actor",
    "resolve_store_source",
    "router",
    "transfer_card_holding",
]
