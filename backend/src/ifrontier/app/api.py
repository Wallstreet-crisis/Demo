from __future__ import annotations

import asyncio
import json
import os
import random
import time
from datetime import datetime, timedelta, timezone

from typing import Any, Dict, List, Optional
from uuid import UUID, uuid4

from ifrontier.core.logger import get_logger

_log = get_logger(__name__)

from fastapi.concurrency import run_in_threadpool
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, RootModel

from ifrontier.app.ws import hub
from ifrontier.domain.events.envelope import EventActor, EventEnvelope, EventEnvelopeJson
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.services.commonbot import run_commonbot_for_earnings
from ifrontier.services.commonbot_emergency import CommonBotEmergencyRunner
from ifrontier.infra.sqlite.ledger import apply_trade_executed, create_account, get_snapshot, list_ledger_entries, spend_cash
from ifrontier.infra.sqlite.market import get_candles, get_last_price, get_price_series, record_trade
from ifrontier.infra.sqlite.orders import cancel_order, list_open_orders, list_open_orders_by_account
from ifrontier.services.matching import submit_limit_order, submit_market_order
from ifrontier.services.market_analytics import get_market_trends, get_quote
from ifrontier.services.valuation import value_account
from ifrontier.domain.players.caste import get_caste_config
from ifrontier.infra.sqlite.db import get_connection, transaction
from ifrontier.infra.sqlite import idempotency as idem
from ifrontier.services.contracts import ContractService
from ifrontier.services.contract_agent import ContractAgent
from ifrontier.services.chat import ChatService
from ifrontier.services.news import NewsService
from ifrontier.services.news_mutation import NewsMutationError, emit_variant_authorized, mutate_variant_charged
from ifrontier.services.news_tick import NewsTickEngine
from ifrontier.domain.news.prototypes import StoreTriggerMode, prototype_registry
from ifrontier.services.game_time import economic_now, load_game_time_config_from_env
from ifrontier.services.market_session import get_market_session
from ifrontier.infra.sqlite.hosting import get_hosting_state, upsert_hosting_state
from ifrontier.services.hosting_scheduler import HostingScheduler
from ifrontier.services.user_capabilities import UserCapabilityFacade
from ifrontier.infra.sqlite.securities import load_securities_pool_from_env, set_status
from ifrontier.infra.sqlite.news import get_card_owner, get_main_card, has_variant, save_news
from ifrontier.services.market_maker import MarketMaker, MarketMakerConfig
from ifrontier.infra.llm.client import LlmClient, LlmConfig, LlmError, extract_first_message_text
from ifrontier.services.app_settings import (
    get_llm_settings_view,
    get_user_preferences,
    load_secure_llm_config,
    save_llm_settings_layered,
    save_llm_settings,
    save_user_preferences,
)

from ifrontier.app.ws import hub

def _make_broadcaster_for_events():
    async def _broadcast(ev: dict) -> None:
        ev_type = ev.get("event_type")
        channels = ["events"]
        if ev_type:
            channels.append(str(ev_type))
        await hub.broadcast_many(channels, ev)

    return _broadcast

from ifrontier.services.victory import PlayerStatus, VictoryService

_victory_service = VictoryService()

def assert_player_can_act(player_id: str):
    """检查玩家是否可以进行操作（未破产且未出局）。"""
    player_id = str(player_id or "").strip()
    if not player_id:
        raise HTTPException(status_code=403, detail="PLAYER_UNKNOWN: identity missing")
    if ":" not in player_id:
        try:
            player_id = get_snapshot(f"user:{player_id}").account_id
        except ValueError:
            pass  # Legacy accounts can have unprefixed IDs.
    try:
        try:
            _victory_service.update_player_settlement(player_id)
        except Exception:
            pass
        snap = get_snapshot(player_id)
        if snap.status == PlayerStatus.BANKRUPT:
            raise HTTPException(status_code=403, detail="PLAYER_BANKRUPT: You have gone bankrupt and can only spectate.")
        if snap.status == PlayerStatus.SPECTATOR:
            raise HTTPException(status_code=403, detail="PLAYER_SPECTATOR: You are currently a spectator.")
    except ValueError:
        pass # 允许新账户或系统操作

router = APIRouter()

_event_store = SqliteEventStore()
_contract_service = ContractService(_event_store)
_contract_agent = ContractAgent()
_chat_service = ChatService(event_store=_event_store)
_news_service = NewsService(_event_store)
_news_tick_engine = NewsTickEngine(_event_store, _news_service, broadcaster=_make_broadcaster_for_events())
_commonbot_emergency_runner = CommonBotEmergencyRunner(
    news=_news_service,
    event_store=_event_store,
    market_data_provider=lambda symbols: get_market_trends(symbols=symbols),
    broadcaster=_make_broadcaster_for_events(),
)
_hosting_scheduler = None

def _news_debug_enabled() -> bool:
    """检查是否开启新闻调试。"""
    return str(os.getenv("IF_NEWS_DEBUG") or "0").strip().lower() in {"1", "true", "yes"}

def _get_room_news_service():
    """获取当前房间的 NewsService 实例。"""
    from ifrontier.infra.sqlite.db import room_id_var
    room_id = room_id_var.get()
    engine = room_manager.get_room_engine(room_id)
    if engine and engine.news_service:
        return engine.news_service
    # 回退到全局实例（兼容性）
    return _news_service


# ---------------------------------------------------------------------------
# Business idempotency for keyed news write endpoints
# ---------------------------------------------------------------------------
#
# Protocol: an optional stable request key is accepted as the
# ``Idempotency-Key`` header or the body field ``request_id``.  Records are
# scoped to (actor, endpoint, key) inside the current room DB; the request
# payload is fingerprinted (not content-deduped) so two different keys with
# the same body remain two legitimate operations.  Requests without a key
# keep the exact legacy behaviour.

_IDEMPOTENCY_REPLAYED_HEADER = "Idempotent-Replayed"


def _idempotency_key(request: Request | None, payload: Dict[str, Any]) -> str | None:
    header_value = request.headers.get("idempotency-key") if request is not None else None
    try:
        return idem.resolve_request_key(header_value, payload.get("request_id"))
    except idem.IdempotencyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def _idempotent_replay_response(replay: idem.Replay) -> JSONResponse:
    return JSONResponse(
        status_code=int(replay.status_code),
        content=replay.body,
        headers={_IDEMPOTENCY_REPLAYED_HEADER: "true"},
    )


def _idempotent_early_replay(
    request: Request | None,
    *,
    endpoint: str,
    actor: str,
    payload: Dict[str, Any],
) -> JSONResponse | None:
    """Return the first response for a completed key before any preconditions."""
    key = _idempotency_key(request, payload)
    if key is None:
        return None
    try:
        replay = idem.peek(endpoint=endpoint, actor=actor, request_key=key, payload=payload)
    except idem.IdempotencyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return _idempotent_replay_response(replay) if replay is not None else None


def _assert_can_act_with_replay(
    request: Request | None,
    *,
    endpoint: str,
    actor: str,
    payload: Dict[str, Any],
    player_id: str,
) -> JSONResponse | None:
    """Keep replay precedence over business-state refusals (e.g. bankruptcy).

    A committed purchase can leave the buyer below the survival line; retrying
    that same keyed request must still return the first result instead of the
    bankruptcy guard.  Genuine new requests keep the guard unchanged.
    """
    try:
        assert_player_can_act(player_id)
    except HTTPException:
        replay: idem.Replay | None = None
        try:
            key = _idempotency_key(request, payload)
            if key is not None:
                replay = idem.peek(endpoint=endpoint, actor=actor, request_key=key, payload=payload)
        except (idem.IdempotencyError, HTTPException):
            replay = None
        if replay is not None:
            return _idempotent_replay_response(replay)
        raise
    return None


def _idempotent_begin(
    request: Request | None,
    *,
    endpoint: str,
    actor: str,
    payload: Dict[str, Any],
) -> idem.Guard:
    key = _idempotency_key(request, payload)
    try:
        return idem.start(endpoint=endpoint, actor=actor, request_key=key, payload=payload)
    except idem.IdempotencyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


def _replay_if_completed(guard: idem.Guard) -> JSONResponse | None:
    if guard.replay is None:
        return None
    return _idempotent_replay_response(guard.replay)


def _broadcast_variant_with_replay(service: Any, **kwargs: Any) -> tuple[int, EventEnvelopeJson, bool]:
    """Call the correlated broadcast API, tolerating service doubles."""
    instance_once = getattr(service, "__dict__", {}).get("broadcast_variant_once")
    if callable(instance_once):
        return instance_once(**kwargs)
    if callable(getattr(type(service), "broadcast_variant_once", None)):
        return service.broadcast_variant_once(**kwargs)
    delivered, event = service.broadcast_variant(**kwargs)
    return delivered, event, False


# ---------------------------------------------------------------------------
# Legacy /news permission guards
# ---------------------------------------------------------------------------
#
# The old player-facing /news routes predate the P2/P3 read/disclosure/ownership
# model.  These small helpers close the remaining bypasses at the HTTP boundary
# by delegating to the shared service predicates in ``services.news_access`` and
# ``services.auth``; the services themselves enforce the same rules for direct
# callers.  Each guard runs *before* any charge/event/delivery is written so a
# refused attack leaves no side effects.


def _news_variant_row(variant_id: str) -> Dict[str, Any] | None:
    from ifrontier.infra.sqlite import news as news_db

    try:
        return news_db.get_variant(str(variant_id))
    except Exception:
        return None


def _authorize_public_broadcast(variant_id: str, actor_id: str) -> None:
    """Check disclosure rights only. Mass delivery requires separate operator authority.

    The version author, the root card owner/publisher, an already public
    version and trusted system actors may publish; a private recipient may
    forward privately through ``/news/propagate`` but must not turn someone
    else's private material into a global broadcast.
    """
    from ifrontier.services.news_access import (
        can_publicly_disclose_variant,
        is_trusted_system_actor,
    )

    row = _news_variant_row(variant_id)
    if row is None:
        raise HTTPException(status_code=404, detail="variant not found")
    if is_trusted_system_actor(actor_id):
        return
    if not can_publicly_disclose_variant(actor_id, row):
        raise HTTPException(status_code=403, detail="not allowed to publicly disclose this version")


def _authorize_propagate_sender(variant_id: str, from_actor_id: str) -> Dict[str, Any]:
    """Legacy ``/news/propagate``: the sender must be able to read the version.

    A private recipient may forward privately (the delivery itself grants the
    recipient read access); public broadcast still requires the disclosure
    right checked by :func:`_authorize_public_broadcast`.
    """
    from ifrontier.services.news_access import can_read_variant, is_trusted_system_actor

    row = _news_variant_row(variant_id)
    if row is None:
        raise HTTPException(status_code=404, detail="variant not found")
    if is_trusted_system_actor(from_actor_id):
        return row
    if not can_read_variant(from_actor_id, row):
        raise HTTPException(status_code=403, detail="sender cannot read this version")
    return row


def _authorize_legacy_grant(card_id: str, granter_id: str) -> None:
    """Legacy ``/news/ownership/grant``: only the card owner/publisher may grant.

    Black-market holdings are single-owner inventory items: their ownership
    must move through the inventory transfer boundary, never by adding a
    co-owner through the old grant route.  Trusted system callers (store
    purchase, scenario issuance) keep their existing behaviour.
    """
    from ifrontier.services.auth import same_actor
    from ifrontier.services.news_access import card_owner_row, is_trusted_system_actor

    card = get_main_card(card_id)
    if card is None:
        raise HTTPException(status_code=404, detail="card not found")
    if is_trusted_system_actor(granter_id):
        return
    if not same_actor(granter_id, card.publisher_id) and card_owner_row(card_id, granter_id) is None:
        raise HTTPException(status_code=403, detail="only the current owner or publisher can grant ownership")
    try:
        has_market_holding = (
            get_connection()
            .execute(
                "SELECT 1 FROM news_inventory_instances WHERE card_id = ? LIMIT 1",
                (str(card_id),),
            )
            .fetchone()
            is not None
        )
    except Exception:
        has_market_holding = False
    if has_market_holding:
        raise HTTPException(
            status_code=409,
            detail="market holdings are single-owner; use the inventory transfer boundary",
        )


def _require_news_operator(request: Request | None, actor_id: str | None = None) -> None:
    """Guard legacy world-operator routes (tick / chain start / suppression).

    Under strict player auth these are author/system operations: only a valid
    ``X-Admin-Token`` may call them (the authz middleware lets an admin token
    through on the operator paths; player tokens reach this guard and are
    refused with 403).  With ``IF_AUTH_REQUIRED=0`` the development
    compatibility switch keeps the old behaviour so legacy scripts/tests run.
    """
    from ifrontier.services.auth import admin_authorized, auth_required

    if not auth_required():
        return
    headers = dict(getattr(request, "headers", {}) or {}) if request is not None else {}
    if admin_authorized(headers):
        return
    raise HTTPException(status_code=403, detail="admin authorization required for news operator routes")


def _get_room_news_tick_engine():
    """获取当前房间的 NewsTickEngine 实例。"""
    from ifrontier.infra.sqlite.db import room_id_var
    room_id = room_id_var.get()
    engine = room_manager.get_room_engine(room_id)
    if engine and engine.news_tick_engine:
        return engine.news_tick_engine
    # 回退到全局实例（兼容性）
    return _news_tick_engine

def _get_room_commonbot_emergency_runner():
    """获取当前房间的 CommonBotEmergencyRunner 实例。"""
    from ifrontier.infra.sqlite.db import room_id_var
    room_id = room_id_var.get()
    engine = room_manager.get_room_engine(room_id)
    if engine and engine.commonbot_emergency_runner:
        return engine.commonbot_emergency_runner
    # 回退到全局实例（兼容性）
    return _commonbot_emergency_runner

def _get_room_chat_service():
    """获取当前房间的 ChatService 实例。"""
    from ifrontier.infra.sqlite.db import room_id_var
    room_id = room_id_var.get()
    engine = room_manager.get_room_engine(room_id)
    if engine and engine.chat_service:
        return engine.chat_service
    # 回退到全局实例（兼容性）
    return _chat_service

def _get_room_contract_service():
    """获取当前房间的 ContractService 实例。"""
    from ifrontier.infra.sqlite.db import room_id_var
    room_id = room_id_var.get()
    engine = room_manager.get_room_engine(room_id)
    if engine and engine.contract_service:
        return engine.contract_service
    # 回退到全局实例（兼容性）
    return _contract_service

# ==========================================
# 房间管理 (Rooms API)
# ==========================================

from ifrontier.app.room_engine import room_manager
from ifrontier.app.room_meta import RoomGameSettings, RoomNewsStoreItemConfig, NewsStoreChainTreeNode, get_local_rooms, create_or_update_room_meta, room_exists, load_room_meta
from ifrontier.app.news_studio_defaults import get_default_scenario_template

class CreateRoomRequest(BaseModel):
    room_id: Optional[str] = None
    player_id: str
    name: Optional[str] = None
    game_settings: Optional[RoomGameSettings] = None

@router.post("/rooms")
async def create_room(req: CreateRoomRequest) -> Dict[str, Any]:
    """创建并拉起一个新的房间引擎"""
    new_room_id = req.room_id
    if not new_room_id:
        import uuid
        new_room_id = f"room_{uuid.uuid4().hex[:8]}"

    create_or_update_room_meta(
        room_id=new_room_id,
        player_id=req.player_id,
        name=req.name,
        game_settings=req.game_settings,
        ensure_game_started=True,
    )
    await room_manager.start_room(new_room_id)
    return {"ok": True, "room_id": new_room_id}

@router.get("/rooms")
async def list_rooms() -> Dict[str, Any]:
    """列出当前运行中的房间"""
    return {"rooms": room_manager.get_active_rooms()}

@router.get("/rooms/local")
async def list_local_rooms() -> Dict[str, Any]:
    """列出本地所有的存档记录"""
    return {"rooms": [r.model_dump() for r in get_local_rooms()]}

class UpdateRoomMetaRequest(BaseModel):
    name: str
    game_settings: Optional[RoomGameSettings] = None

@router.post("/rooms/{room_id}/meta")
async def update_room_meta(room_id: str, req: UpdateRoomMetaRequest) -> Dict[str, Any]:
    # player_id 不重要，仅用于更新名称
    meta = create_or_update_room_meta(
        room_id=room_id,
        player_id="UNKNOWN",
        name=req.name,
        game_settings=req.game_settings,
    )
    return {"ok": True, "meta": meta.model_dump()}

@router.post("/rooms/{room_id}/close")
async def close_room(room_id: str) -> Dict[str, Any]:
    """关闭指定的房间并停止其所有调度器"""
    await room_manager.stop_room(room_id)
    return {"ok": True}

@router.post("/rooms/{room_id}/activate")
async def activate_room(room_id: str) -> Dict[str, Any]:
    """仅供房主本地恢复存档时显式激活房间引擎。"""
    if room_id != "default" and not room_exists(room_id):
        raise HTTPException(status_code=404, detail="room does not exist")
    create_or_update_room_meta(room_id=room_id, player_id="UNKNOWN", ensure_game_started=True)
    await room_manager.start_room(room_id)
    return {"ok": True, "room_id": room_id}

@router.get("/rooms/network_join")
async def network_join_check() -> Dict[str, Any]:
    """
    供远程客户端验证连接是否成功，并返回当前后端可供加入的“已启动房间”列表。
    离线存档不允许通过网络直接加入，必须由房主先本地恢复/启动。
    """
    from ifrontier.app.room_meta import get_room_meta_path
    import json

    active_room_ids = set(room_manager.get_active_rooms())
    rooms = []

    for room_id in active_room_ids:
        meta_path = get_room_meta_path(room_id)
        if meta_path.exists():
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    rooms.append(json.load(f))
                continue
            except Exception:
                pass
        rooms.append({"room_id": room_id, "name": room_id, "player_id": "UNKNOWN", "created_at": "", "updated_at": ""})

    # 按更新时间倒序排序
    rooms.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    return {"ok": True, "rooms": rooms}

@router.delete("/rooms/{room_id}")
async def delete_room(room_id: str) -> Dict[str, Any]:
    """删除指定的房间档案及其数据文件"""
    await room_manager.stop_room(room_id)
    
    from ifrontier.app.room_meta import get_rooms_dir, get_legacy_db_path, get_room_meta_path
    import shutil
    
    if room_id == "default":
        # 删除 legacy db
        db_path = get_legacy_db_path()
        meta_path = get_room_meta_path("default")
        if db_path.exists():
            db_path.unlink()
        if meta_path.exists():
            meta_path.unlink()
    else:
        room_dir = get_rooms_dir() / room_id
        if room_dir.exists() and room_dir.is_dir():
            shutil.rmtree(room_dir, ignore_errors=True)
            
    return {"ok": True}

# ==========================================

@router.post("/debug/bots/reset_balances")
async def debug_bots_reset_balances() -> Dict[str, Any]:
    """强制刷新全服 Bot 的资金和持仓。"""
    try:
        from ifrontier.infra.sqlite.bots import init_bot_accounts
        init_bot_accounts()
        return {"ok": True, "message": "Bot balances and positions reset to aggressive levels."}
    except Exception as exc:
        _log.warning("Failed to reset bot balances: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))

@router.get("/health")
def health() -> Dict[str, str]:
    return {"status": "ok"}


class AppDisplaySettings(BaseModel):
    price_color_scheme: str = "cn_red_up"
    compact_quotes: bool = False
    show_market_phase_badge: bool = True


class AppPreferencesResponse(BaseModel):
    actor_id: str
    language: str
    rise_color: str
    display: AppDisplaySettings
    updated_at: Optional[str] = None


class AppPreferencesUpdateRequest(BaseModel):
    actor_id: str
    language: Optional[str] = None
    rise_color: Optional[str] = None
    display: Optional[Dict[str, Any]] = None


class LlmSettingsResponse(BaseModel):
    actor_id: str
    can_manage: bool
    provider: str
    model: str
    base_url: str
    timeout_seconds: float
    profiles: Dict[str, Any] = {}
    routing: Dict[str, str] = {}
    providers_supported: List[str] = []
    provider_api_key_masks: Dict[str, Optional[str]] = {}
    has_api_key: bool
    api_key_masked: Optional[str] = None


class LlmSettingsUpdateRequest(BaseModel):
    actor_id: str
    provider: str = "openrouter"
    model: str = "google/gemini-2.5-flash"
    base_url: str = "https://openrouter.ai/api/v1"
    timeout_seconds: float = 20.0
    profiles: Optional[Dict[str, Any]] = None
    routing: Optional[Dict[str, str]] = None
    api_key: Optional[str] = None
    api_keys: Optional[Dict[str, str]] = None


class LlmConnectionTestRequest(BaseModel):
    actor_id: str
    provider: str = "openrouter"
    model: str = "google/gemini-2.5-flash"
    base_url: str = "https://openrouter.ai/api/v1"
    timeout_seconds: float = 20.0
    api_key: Optional[str] = None


class LlmConnectionTestResponse(BaseModel):
    ok: bool
    provider: str
    model: str
    base_url: str
    message: str
    model_count: int = 0
    first_model: Optional[str] = None


class LlmNetworkDiagnosticRequest(BaseModel):
    actor_id: str
    providers: Optional[List[str]] = None
    api_keys: Optional[Dict[str, str]] = None
    timeout_seconds: float = 12.0


class LlmNetworkDiagnosticItem(BaseModel):
    provider: str
    base_url: str
    ok: bool
    latency_ms: float
    message: str
    model_count: int = 0
    first_model: Optional[str] = None


class LlmNetworkDiagnosticResponse(BaseModel):
    items: List[LlmNetworkDiagnosticItem]


@router.get("/settings/preferences/{actor_id}")
async def settings_get_preferences(actor_id: str) -> AppPreferencesResponse:
    prefs = get_user_preferences(actor_id)
    return AppPreferencesResponse(
        actor_id=str(actor_id),
        language=str(prefs.get("language") or "zh-CN"),
        rise_color=str(prefs.get("rise_color") or "red_up"),
        display=AppDisplaySettings(**dict(prefs.get("display") or {})),
        updated_at=prefs.get("updated_at"),
    )


@router.post("/settings/preferences")
async def settings_save_preferences(req: AppPreferencesUpdateRequest) -> AppPreferencesResponse:
    prefs = save_user_preferences(
        actor_id=req.actor_id,
        language=req.language,
        rise_color=req.rise_color,
        display=dict(req.display or {}),
    )
    return AppPreferencesResponse(
        actor_id=str(req.actor_id),
        language=str(prefs.get("language") or "zh-CN"),
        rise_color=str(prefs.get("rise_color") or "red_up"),
        display=AppDisplaySettings(**dict(prefs.get("display") or {})),
        updated_at=prefs.get("updated_at"),
    )


@router.get("/settings/llm/{actor_id}")
async def settings_get_llm(actor_id: str) -> LlmSettingsResponse:
    cfg = get_llm_settings_view(actor_id=actor_id)
    return LlmSettingsResponse(actor_id=str(actor_id), **cfg)


@router.post("/settings/llm")
async def settings_save_llm(req: LlmSettingsUpdateRequest) -> LlmSettingsResponse:
    try:
        if req.profiles is not None or req.routing is not None:
            cfg = save_llm_settings_layered(
                actor_id=req.actor_id,
                provider=req.provider,
                api_key=req.api_key,
                api_keys=dict(req.api_keys or {}),
                profiles=dict(req.profiles or {}),
                routing=dict(req.routing or {}),
            )
        else:
            cfg = save_llm_settings(
                actor_id=req.actor_id,
                provider=req.provider,
                model=req.model,
                base_url=req.base_url,
                timeout_seconds=float(req.timeout_seconds),
                api_key=req.api_key,
            )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return LlmSettingsResponse(actor_id=str(req.actor_id), **cfg)


@router.post("/settings/llm/test")
async def settings_test_llm(req: LlmConnectionTestRequest) -> LlmConnectionTestResponse:
    view = get_llm_settings_view(actor_id=req.actor_id)
    if not bool(view.get("can_manage")):
        raise HTTPException(status_code=403, detail="actor is not allowed to manage llm settings")

    provider = str(req.provider or "openrouter").strip().lower()
    current = load_secure_llm_config()
    current_keys = current.get("api_keys") or {}
    legacy_provider = str(current.get("provider") or provider or "openrouter").strip().lower()
    legacy_api_key = str(current.get("api_key") or "").strip()
    if legacy_api_key and legacy_provider not in current_keys:
        current_keys = {**dict(current_keys), legacy_provider: legacy_api_key}
    api_key = str(req.api_key).strip() if req.api_key is not None and str(req.api_key).strip() else str(current_keys.get(provider) or "")
    if not api_key:
        raise HTTPException(status_code=400, detail="api_key is required for connection test")

    client = LlmClient(
        LlmConfig(
            provider=provider,
            api_key=api_key,
            model=str(req.model or current.get("model") or "google/gemini-2.5-flash"),
            base_url=str(req.base_url or current.get("base_url") or str(view.get("base_url") or "https://openrouter.ai/api/v1")),
            timeout_seconds=float(req.timeout_seconds or current.get("timeout_seconds") or 20.0),
        )
    )
    try:
        result = client.chat_completions(
            system="You are a connectivity probe. Reply with a single token: OK",
            user="Respond with OK only.",
            temperature=0.0,
            max_tokens=8,
        )
    except LlmError as exc:
        return LlmConnectionTestResponse(
            ok=False,
            provider=provider,
            model=str(req.model or current.get("model") or "google/gemini-2.5-flash"),
            base_url=str(req.base_url or current.get("base_url") or str(view.get("base_url") or "https://openrouter.ai/api/v1")),
            message=str(exc)[:500] or "LLM connection failed",
        )

    return LlmConnectionTestResponse(
        ok=True,
        provider=provider,
        model=str(req.model or current.get("model") or "google/gemini-2.5-flash"),
        base_url=str(req.base_url or current.get("base_url") or str(view.get("base_url") or "https://openrouter.ai/api/v1")),
        message="指定模型可用",
        model_count=int(len(result.get("choices") or [])),
        first_model=extract_first_message_text(result)[:80] or None,
    )


@router.post("/settings/llm/diagnostics")
async def settings_llm_diagnostics(req: LlmNetworkDiagnosticRequest) -> LlmNetworkDiagnosticResponse:
    view = get_llm_settings_view(actor_id=req.actor_id)
    if not bool(view.get("can_manage")):
        raise HTTPException(status_code=403, detail="actor is not allowed to manage llm settings")

    current = load_secure_llm_config()
    stored_keys = dict(current.get("api_keys") or {})
    legacy_provider = str(current.get("provider") or "openrouter").strip().lower()
    legacy_api_key = str(current.get("api_key") or "").strip()
    if legacy_api_key and legacy_provider not in stored_keys:
        stored_keys[legacy_provider] = legacy_api_key
    req_keys = {str(k).strip().lower(): str(v).strip() for k, v in dict(req.api_keys or {}).items() if str(v).strip()}
    merged_keys = {**stored_keys, **req_keys}
    providers = [
        str(x).strip().lower()
        for x in (req.providers or view.get("providers_supported") or ["openrouter", "deepseek", "minimax", "kimi", "openai", "anthropic", "google", "xai"])
        if str(x).strip()
    ]

    base_url_map = {
        "openrouter": "https://openrouter.ai/api/v1",
        "deepseek": "https://api.deepseek.com/v1",
        "minimax": "https://api.minimax.chat/v1",
        "kimi": "https://api.moonshot.cn/v1",
        "openai": "https://api.openai.com/v1",
        "anthropic": "https://api.anthropic.com/v1",
        "google": "https://generativelanguage.googleapis.com/v1beta/openai",
        "xai": "https://api.x.ai/v1",
    }
    default_model_map = {
        "openrouter": "google/gemini-2.5-flash",
        "deepseek": "deepseek-chat",
        "minimax": "MiniMax-M1",
        "kimi": "kimi-k2-0711-preview",
        "openai": "gpt-4.1-mini",
        "anthropic": "claude-sonnet-4-20250514",
        "google": "gemini-2.5-flash",
        "xai": "grok-3-mini",
    }

    items: List[LlmNetworkDiagnosticItem] = []
    for provider in providers:
        api_key = str(merged_keys.get(provider) or "").strip()
        if not api_key:
            items.append(
                LlmNetworkDiagnosticItem(
                    provider=provider,
                    base_url=str(base_url_map.get(provider) or ""),
                    ok=False,
                    latency_ms=0.0,
                    message="missing api key",
                )
            )
            continue

        started_at = time.perf_counter()
        client = LlmClient(
            LlmConfig(
                provider=provider,
                api_key=api_key,
                model=str(default_model_map.get(provider) or ""),
                base_url=str(base_url_map.get(provider) or ""),
                timeout_seconds=float(req.timeout_seconds or 12.0),
            )
        )
        try:
            ping = client.ping()
            items.append(
                LlmNetworkDiagnosticItem(
                    provider=provider,
                    base_url=str(base_url_map.get(provider) or ""),
                    ok=True,
                    latency_ms=(time.perf_counter() - started_at) * 1000.0,
                    message="models endpoint reachable",
                    model_count=int(ping.get("model_count") or 0),
                    first_model=ping.get("first_model"),
                )
            )
        except LlmError as exc:
            items.append(
                LlmNetworkDiagnosticItem(
                    provider=provider,
                    base_url=str(base_url_map.get(provider) or ""),
                    ok=False,
                    latency_ms=(time.perf_counter() - started_at) * 1000.0,
                    message=str(exc)[:500] or "diagnostic failed",
                )
            )

    return LlmNetworkDiagnosticResponse(items=items)

class DebugSecuritiesSetStatusRequest(BaseModel):
    symbol: str
    status: str

class DebugMarketMakerTickResponse(BaseModel):
    placed: int

@router.post("/debug/securities/load_pool")
async def debug_securities_load_pool() -> Dict[str, Any]:
    try:
        load_securities_pool_from_env()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}

@router.post("/debug/securities/set_status")
async def debug_securities_set_status(req: DebugSecuritiesSetStatusRequest) -> Dict[str, Any]:
    try:
        set_status(symbol=req.symbol, status=req.status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}

@router.post("/debug/market_maker/tick_once")
async def debug_market_maker_tick_once() -> DebugMarketMakerTickResponse:
    cfg = MarketMakerConfig(
        account_id=str(os.getenv("IF_MARKET_MAKER_ACCOUNT_ID") or "mm:1"),
        spread_pct=float(os.getenv("IF_MARKET_MAKER_SPREAD_PCT") or "0.02"),
        min_qty=float(os.getenv("IF_MARKET_MAKER_MIN_QTY") or "1.0"),
    )
    mm = MarketMaker(cfg=cfg)
    matches = mm.tick_once()
    return DebugMarketMakerTickResponse(placed=int(len(matches or [])))

class DebugEmitEventRequest(BaseModel):
    event_type: EventType
    payload: Dict[str, Any]
    actor_user_id: Optional[str] = None
    actor_agent_id: Optional[str] = None
    correlation_id: Optional[UUID] = None
    causation_id: Optional[UUID] = None

class DebugEmitEventResponse(BaseModel):
    event_id: UUID
    correlation_id: Optional[UUID]

@router.post("/debug/emit_event")
async def debug_emit_event(req: DebugEmitEventRequest) -> DebugEmitEventResponse:
    envelope = EventEnvelope[_AnyPayload](
        event_type=req.event_type,
        occurred_at=datetime.now(timezone.utc),
        correlation_id=req.correlation_id or uuid4(),
        causation_id=req.causation_id,
        actor=EventActor(user_id=req.actor_user_id, agent_id=req.actor_agent_id),
        payload=_AnyPayload(req.payload),
    )

    event_json = EventEnvelopeJson.from_envelope(envelope)
    _event_store.append(event_json)

    dumped = event_json.model_dump()
    await hub.broadcast_many(["events", str(req.event_type)], dumped)

    return DebugEmitEventResponse(event_id=event_json.event_id, correlation_id=event_json.correlation_id)

class NewsStoreCatalogItem(BaseModel):
    kind: str
    price_cash: float
    requires_symbols: bool
    trigger_mode: str
    chain_kind: str
    preview_text: str
    description: str
    rarity: str
    faction: str | None = None
    default_ttl_hours: int = 6
    preview_image_uri: str | None = None
    tags: List[str] = []
    symbol: str | None = None
    chain_defaults: Dict[str, Any] | None = None

class NewsStoreCatalogResponse(BaseModel):
    items: List[NewsStoreCatalogItem]
    expires_at: str


def _load_global_scenario_meta_record(scenario_id: str) -> Dict[str, Any] | None:
    conn = _get_global_news_db_conn()
    row = conn.execute(
        "SELECT * FROM news_scenario_meta WHERE scenario_id = ? LIMIT 1",
        (scenario_id,),
    ).fetchone()
    if row is None:
        return None

    worldview_raw = row["worldview_json"] if "worldview_json" in row.keys() else None
    store_items_raw = row["news_store_items_json"] if "news_store_items_json" in row.keys() else None
    return {
        "scenario_id": scenario_id,
        "background_story": str(row["background_story"] or ""),
        "worldview": _parse_scenario_worldview(json.loads(worldview_raw) if worldview_raw else {}),
        "news_store_items": _parse_scenario_store_items(json.loads(store_items_raw) if store_items_raw else []),
        "created_at": row["created_at"] or None,
        "updated_at": row["updated_at"] or None,
    }


def _resolve_active_news_store_items() -> tuple[str, list[RoomNewsStoreItemConfig], str | None]:
    from ifrontier.infra.sqlite.db import room_id_var
    from ifrontier.services.world_template_room import get_room_store_items

    room_id = room_id_var.get()
    room_meta = load_room_meta(room_id)
    if room_meta is None:
        return "blueprint", [], None

    scenario_id = room_meta.game_settings.scenario_id

    # A room's frozen template snapshot wins over hot-edited global authoring
    # data.  None means a legacy room without a snapshot: keep the old path.
    snapshot_items = get_room_store_items(room_id)
    if snapshot_items is not None:
        items = [
            item
            for item in _parse_scenario_store_items(snapshot_items)
            if bool(getattr(item, "enabled", True))
        ]
        return "snapshot", items, scenario_id

    if scenario_id:
        scenario_meta = _load_global_scenario_meta_record(scenario_id)
        scenario_items = []
        if scenario_meta is not None:
            scenario_items = [item for item in scenario_meta["news_store_items"] if bool(getattr(item, "enabled", True))]
        if scenario_items:
            return "scenario", scenario_items, scenario_id
        return "scenario", [], scenario_id

    room_items = [item for item in room_meta.game_settings.news_store_items if bool(getattr(item, "enabled", True))]
    if room_items:
        return "room", room_items, None

    return "blueprint", [], None


def _build_store_catalog_item_from_config(
    *,
    item: RoomNewsStoreItemConfig,
    sec_symbols: list[str],
) -> NewsStoreCatalogItem:
    bp_pool = prototype_registry.find_by_kind(str(item.kind).upper())
    bp = bp_pool[0] if bp_pool else None

    assigned_symbol: str | None = None
    if bool(getattr(item, "requires_symbols", False)):
        assigned_symbol = str(sec_symbols[0]) if sec_symbols else None

    preview_symbols = [assigned_symbol] if assigned_symbol else []
    preview = str(item.description or item.kind)
    if bp is not None:
        presets_texts = _get_room_news_service().get_preset_templates(kind=str(item.kind), symbols=preview_symbols)
        preview = (
            random.choice(presets_texts)
            if presets_texts
            else _get_room_news_service().get_preset_template(kind=str(item.kind), symbols=preview_symbols)
        )

    return NewsStoreCatalogItem(
        kind=str(item.kind),
        price_cash=float(item.price_cash or 0.0),
        requires_symbols=bool(item.requires_symbols),
        trigger_mode=str(item.trigger_mode or "IMMEDIATE").upper(),
        chain_kind=str(item.chain_kind or item.kind).upper(),
        preview_text=str(preview),
        description=str(item.description or ""),
        rarity=str(item.rarity or (str(getattr(bp.rarity, "value", bp.rarity)) if bp else "COMMON")).upper(),
        faction=bp.faction if bp else None,
        default_ttl_hours=int(bp.default_ttl_hours if bp else 6),
        preview_image_uri=(bp.image_pool[0] if bp and bp.image_pool else None),
        tags=list(item.tags or []),
        symbol=assigned_symbol,
        chain_defaults=dict(item.chain_defaults or {}) or None,
    )


def _resolve_active_store_item(kind_key: str) -> tuple[str, RoomNewsStoreItemConfig | None, str | None, RoomNewsStoreItemConfig | None]:
    source, items, scenario_id = _resolve_active_news_store_items()
    kind_upper = str(kind_key or "").upper()
    matched_item = next((item for item in items if str(item.kind or "").upper() == kind_upper), None)
    if source != "blueprint":
        return source, matched_item, scenario_id, None

    from ifrontier.infra.sqlite.db import room_id_var

    room_meta = load_room_meta(room_id_var.get())
    legacy_item = None
    if room_meta is not None:
        legacy_item = next((item for item in room_meta.game_settings.news_store_items if str(item.kind or "").upper() == kind_upper), None)
    return source, None, None, legacy_item

@router.get("/news/store/catalog")
async def news_store_catalog(
    user_id: str, force_refresh: bool = False, request: Request = None
) -> NewsStoreCatalogResponse:
    # Server-quoted shelf (offers, stock, buyer scope, server price).  The
    # legacy endpoint keeps its response fields and identity rules.
    from ifrontier.app.market_inventory_api import legacy_store_catalog_payload
    from ifrontier.services.news_market_common import MarketError

    try:
        payload = legacy_store_catalog_payload(
            str(user_id), request=request, force_refresh=bool(force_refresh)
        )
    except MarketError as exc:
        raise HTTPException(status_code=int(exc.status_code), detail=exc.detail()) from exc
    return NewsStoreCatalogResponse(
        items=[NewsStoreCatalogItem(**item) for item in payload.get("items", [])],
        expires_at=str(payload.get("expires_at") or ""),
    )

    from ifrontier.infra.sqlite.securities import list_securities
    
    # 1. 获取玩家资产水平
    try:
        snapshot = get_snapshot(user_id)
        player_net_worth = float(snapshot.total_valuation)
    except Exception:
        player_net_worth = 0.0

    sec_symbols = [s.symbol for s in list_securities()]
    if not sec_symbols:
        sec_symbols = ["BLUEGOLD"]

    out: List[NewsStoreCatalogItem] = []
    source, active_items, _scenario_id = _resolve_active_news_store_items()
    if source == "blueprint":
        # 2. 仅在没有场景/房间配置时，回退到蓝图默认货架。
        shelf_result = _get_room_news_service().generate_market_shelf(
            player_id=user_id,
            player_net_worth=player_net_worth,
            shelf_size=8,
            force_refresh=force_refresh,
        )
        shelf_items = shelf_result.get("items", [])
        expires_at = shelf_result.get("expires_at", "")

        for bp, price in shelf_items:
            kind = str(bp.kind)

            assigned_symbol: str | None = None
            if bool(getattr(bp, "store_requires_symbols", False)):
                assigned_symbol = str(sec_symbols[0]) if sec_symbols else None

            preview_symbols = [assigned_symbol] if assigned_symbol else []
            presets_texts = _get_room_news_service().get_preset_templates(kind=kind, symbols=preview_symbols)
            preview = (
                random.choice(presets_texts)
                if presets_texts
                else _get_room_news_service().get_preset_template(kind=kind, symbols=preview_symbols)
            )

            catalog_item = bp.resolve_store_catalog_item(price_cash=float(price), symbol=assigned_symbol)
            catalog_item["preview_text"] = str(preview)

            out.append(NewsStoreCatalogItem(**catalog_item))

        return NewsStoreCatalogResponse(items=out, expires_at=expires_at)

    # 场景/房间配置优先：仅返回配置的商品，不混入蓝图默认商店
    for item in active_items:
        out.append(_build_store_catalog_item_from_config(item=item, sec_symbols=sec_symbols))

    expires_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    return NewsStoreCatalogResponse(items=out, expires_at=expires_at)

class NewsInboxResponseItem(BaseModel):
    delivery_id: str
    card_id: str
    variant_id: str
    kind: str
    from_actor_id: str
    visibility_level: str
    delivery_reason: str
    delivered_at: str
    text: str
    symbols: List[str] = []
    tags: List[str] = []
    truth_payload: Optional[Dict[str, Any]] = None
    owns_card: bool = False
    rarity: str = "COMMON"
    faction: Optional[str] = None
    # Reader-visible rewrite state and the author's public claim (service-level
    # list_inbox already computes these; the legacy response model used to drop
    # them).  ``claim_panel`` is an optional display string supplied by the
    # mutation service; hidden truth/risk data is never part of the model.
    visible_claim: Optional[Dict[str, Any]] = None
    claim_text: Optional[str] = None
    claim_panel: Optional[str] = None
    is_rewritten: Optional[bool] = None
    rewrite_layers: Optional[int] = None
    issuance: Optional[str] = None

class NewsInboxResponse(BaseModel):
    items: List[NewsInboxResponseItem]

@router.get("/news/inbox/{player_id}")
async def news_inbox(player_id: str, limit: int = 50) -> NewsInboxResponse:
    items = _get_room_news_service().list_inbox(player_id=player_id, limit=limit)
    return NewsInboxResponse(items=[NewsInboxResponseItem(**it) for it in items])

class NewsFeedItem(BaseModel):
    variant_id: str
    card_id: str
    kind: str
    author_id: str
    text: str
    image_uri: Optional[str] = None
    created_at: str
    symbols: List[str] = []
    tags: List[str] = []
    rarity: str = "COMMON"
    faction: Optional[str] = None

class NewsFeedResponse(BaseModel):
    items: List[NewsFeedItem]

@router.get("/news/public/feed")
async def news_public_feed(limit: int = 20) -> NewsFeedResponse:
    """主动查询已公开的版本，包含玩家公开稿和系统广播。"""
    from ifrontier.infra.sqlite import news as news_db

    rows = news_db.list_news(limit=limit)
    items = []
    for r in rows:
        variant_id = getattr(r, "variant_id", None) or ""
        card_id = getattr(r, "card_id", None) or ""
        kind = getattr(r, "kind", None) or "SYSTEM"
        author_id = getattr(r, "publisher_id", None) or getattr(r, "author_id", None) or "SYSTEM"
        text = getattr(r, "text", None) or ""
        image_uri = getattr(r, "image_uri", None)
        created_at = getattr(r, "published_at", None) or getattr(r, "created_at", None) or ""
        symbols = getattr(r, "symbols", None) or []
        tags = getattr(r, "tags", None) or []
        items.append(NewsFeedItem(
            variant_id=variant_id,
            card_id=card_id,
            kind=kind,
            author_id=author_id,
            text=text,
            image_uri=image_uri,
            created_at=created_at,
            symbols=symbols,
            tags=tags,
            rarity=getattr(r, "rarity", "COMMON") or "COMMON",
            faction=getattr(r, "faction", None),
        ))
    return NewsFeedResponse(items=items)

class DebugNewsChainsResponse(BaseModel):
    items: List[Dict[str, Any]]

@router.get("/debug/news/chains")
async def debug_news_chains(limit: int = 50) -> DebugNewsChainsResponse:
    if not _news_debug_enabled():
        raise HTTPException(status_code=403, detail="news debug disabled")

    from ifrontier.infra.sqlite import news_chain as news_chain_db

    rows = news_chain_db.list_all_chains(limit=limit)
    return DebugNewsChainsResponse(items=rows)

class DebugNewsChainResponse(BaseModel):
    chain: Dict[str, Any] | None = None
    major_card: Dict[str, Any] | None = None
    variants: List[Dict[str, Any]] = []

@router.get("/debug/news/chains/{chain_id}")
async def debug_news_chain(chain_id: str, variants_limit: int = 50) -> DebugNewsChainResponse:
    if not _news_debug_enabled():
        raise HTTPException(status_code=403, detail="news debug disabled")

    from ifrontier.infra.sqlite import news_chain as news_chain_db
    from ifrontier.infra.sqlite import news as news_db

    chain_data = news_chain_db.get_chain_by_id(chain_id)
    major_card = None
    if chain_data and chain_data.get("major_card_id"):
        major_card = news_db.get_news(chain_data["major_card_id"])

    variants = []
    if chain_data and chain_data.get("major_card_id"):
        variants = news_db.list_variants_by_card(chain_data["major_card_id"], variants_limit)

    return DebugNewsChainResponse(
        chain=chain_data,
        major_card=dict(major_card) if major_card else None,
        variants=variants
    )

class DebugNewsDeliveriesResponse(BaseModel):
    items: List[Dict[str, Any]]

@router.get("/debug/news/deliveries")
async def debug_news_deliveries(variant_id: str, limit: int = 200) -> DebugNewsDeliveriesResponse:
    if not _news_debug_enabled():
        raise HTTPException(status_code=403, detail="news debug disabled")

    from ifrontier.infra.sqlite import news as news_db

    rows = news_db.list_deliveries_by_variant(variant_id, limit)
    return DebugNewsDeliveriesResponse(items=rows)

class DebugEventsByCorrelationResponse(BaseModel):
    items: List[Dict[str, Any]]

@router.get("/debug/events/by_correlation/{correlation_id}")
async def debug_events_by_correlation(correlation_id: str, limit: int = 200) -> DebugEventsByCorrelationResponse:
    if not _news_debug_enabled():
        raise HTTPException(status_code=403, detail="news debug disabled")

    try:
        corr = UUID(str(correlation_id))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="invalid correlation_id") from exc

    events = _event_store.list_by_correlation_id(corr, limit=int(limit))
    return DebugEventsByCorrelationResponse(
        items=[
            {
                "event_id": e.event_id,
                "event_type": e.event_type,
                "occurred_at": e.occurred_at,
                "correlation_id": e.correlation_id,
                "causation_id": e.causation_id,
                "actor": e.actor,
                "payload": e.payload,
            }
            for e in events
        ]
    )

class _AnyPayload(RootModel[Dict[str, Any]]):
    pass

class HostingStatusResponse(BaseModel):
    user_id: str
    enabled: bool
    status: str
    updated_at: str

class HostingEnableResponse(BaseModel):
    state: HostingStatusResponse
    event_id: UUID
    correlation_id: UUID | None

class HostingDisableResponse(BaseModel):
    state: HostingStatusResponse
    event_id: UUID
    correlation_id: UUID | None


def _infer_caste_for_account(account_id: str) -> str | None:
    """为托管 AI 账户推断一个合理的入局阶级。

    依据账户命名中的玩家类型粗略分层，让新创建的 AI 托管账户
    也能拿到与 bootstrap 玩家一致的初始资金：
      - 对冲/机构/内幕/动量/套利/做市 => ELITE (1M)
      - 普通交易者/投机客/逆势 => MIDDLE (200K)
      - 散户 => WORKING (50K)
    """
    low = str(account_id).lower()
    if any(k in low for k in ("hedge", "inst", "insider", "momenta", "arb", "mm")):
        return "ELITE"
    if any(k in low for k in ("retail",)):
        return "WORKING"
    if any(k in low for k in ("trader", "spec", "contrarian")):
        return "MIDDLE"
    return None


@router.post("/hosting/{user_id}/enable")
async def hosting_enable(user_id: str) -> HostingEnableResponse:
    prefixed = f"user:{user_id}" if not user_id.startswith("user:") else user_id
    assert_player_can_act(prefixed)
    try:
        snap = get_snapshot(prefixed)
    except Exception:
        snap = None
    if snap is None:
        # AI 托管玩家也应有入局资金，否则无法参与真实交易。
        # 与 /players/bootstrap 一致：优先 caste 配置，其次环境变量，最后 0。
        caste_id = _infer_caste_for_account(prefixed)
        c_cfg = get_caste_config(caste_id) if caste_id else None
        initial_cash = float(os.getenv("IF_HOSTING_INITIAL_CASH") or "0") or (c_cfg.initial_cash if c_cfg else 0.0)
        create_account(prefixed, owner_type="user", initial_cash=float(initial_cash), caste_id=caste_id)
    elif os.getenv("IF_HOSTING_TOPUP_EMPTY_ACCOUNTS", "").lower() in ("1", "true", "yes"):
        # 修复遗留空账户：cash=0 且无持仓时按 caste 补发初始资金（幂等，仅生效一次）。
        if snap.cash == 0 and not snap.positions and snap.caste_id is None:
            caste_id = _infer_caste_for_account(prefixed)
            c_cfg = get_caste_config(caste_id) if caste_id else None
            bonus_cash = (c_cfg.initial_cash if c_cfg else 0.0) or float(os.getenv("IF_HOSTING_INITIAL_CASH") or "0")
            if bonus_cash > 0:
                conn = get_connection()
                with conn:
                    conn.execute(
                        "UPDATE accounts SET caste_id = ?, cash = ? WHERE account_id = ?",
                        (caste_id, bonus_cash, prefixed),
                    )
    st = upsert_hosting_state(user_id=user_id, enabled=True, status="ON_IDLE")
    from ifrontier.domain.events.payloads import AiHostingStateChangedPayload
    
    payload = AiHostingStateChangedPayload(
        user_id=str(user_id),
        enabled=True,
        status="ON_IDLE",
        changed_at=datetime.now(timezone.utc),
    )
    env = EventEnvelope[AiHostingStateChangedPayload](
        event_type=EventType.AI_HOSTING_STATE_CHANGED,
        correlation_id=uuid4(),
        actor=EventActor(agent_id=f"hosting:{user_id}"),
        payload=payload,
    )
    
    ev = EventEnvelopeJson.from_envelope(env)
    _event_store.append(ev)
    dumped = ev.model_dump()
    await hub.broadcast_many(["events", str(EventType.AI_HOSTING_STATE_CHANGED)], dumped)

    return HostingEnableResponse(
        state=HostingStatusResponse(
            user_id=st.user_id,
            enabled=bool(st.enabled),
            status=str(st.status),
            updated_at=str(st.updated_at),
        ),
        event_id=ev.event_id,
        correlation_id=ev.correlation_id,
    )

@router.post("/hosting/{user_id}/disable")
async def hosting_disable(user_id: str) -> HostingDisableResponse:
    st = upsert_hosting_state(user_id=user_id, enabled=False, status="OFF")
    from ifrontier.domain.events.payloads import AiHostingStateChangedPayload
    
    payload = AiHostingStateChangedPayload(
        user_id=str(user_id),
        enabled=False,
        status="OFF",
        changed_at=datetime.now(timezone.utc),
    )
    env = EventEnvelope[AiHostingStateChangedPayload](
        event_type=EventType.AI_HOSTING_STATE_CHANGED,
        correlation_id=uuid4(),
        actor=EventActor(agent_id=f"hosting:{user_id}"),
        payload=payload,
    )
    
    ev = EventEnvelopeJson.from_envelope(env)
    _event_store.append(ev)
    dumped = ev.model_dump()
    await hub.broadcast_many(["events", str(EventType.AI_HOSTING_STATE_CHANGED)], dumped)

    return HostingDisableResponse(
        state=HostingStatusResponse(
            user_id=st.user_id,
            enabled=bool(st.enabled),
            status=str(st.status),
            updated_at=str(st.updated_at),
        ),
        event_id=ev.event_id,
        correlation_id=ev.correlation_id,
    )

@router.get("/hosting/{user_id}/status")
async def hosting_status(user_id: str) -> HostingStatusResponse:
    st = get_hosting_state(user_id)
    if st is None:
        st = upsert_hosting_state(user_id=user_id, enabled=False, status="OFF")
    return HostingStatusResponse(
        user_id=st.user_id,
        enabled=bool(st.enabled),
        status=str(st.status),
        updated_at=str(st.updated_at),
    )

class HostingDebugTickResponse(BaseModel):
    ok: bool

@router.post("/hosting/debug/tick_once")
async def hosting_debug_tick_once() -> HostingDebugTickResponse:
    sched = _hosting_scheduler
    if sched is None:
        # 测试环境中 TestClient 可能不会触发 lifespan，导致 scheduler 未启动。
        # debug 接口允许临时构造 scheduler 并执行一次 tick。
        sched = HostingScheduler(
            min_players=8,
            tick_interval_seconds=1.0,
            max_per_tick=2,
            channel_for_online_stats="events",
            get_channel_size=hub.get_channel_size,
            broadcaster=_make_broadcaster_for_events(),
            make_facade=make_user_facade,
        )
    await sched.tick_once(bypass_human_gate=True)
    return HostingDebugTickResponse(ok=True)

def _make_broadcaster_for_events():
    async def _broadcast(ev: dict) -> None:
        ev_type = ev.get("event_type")
        channels = ["events"]
        if ev_type:
            channels.append(str(ev_type))
        await hub.broadcast_many(channels, ev)

    return _broadcast

def make_user_facade(user_id: str) -> UserCapabilityFacade:
    return UserCapabilityFacade(
        user_id=user_id,
        contract_service=_contract_service,
        contract_agent=_contract_agent,
        chat_service=_chat_service,
        news_service=_news_service,
        event_store=_event_store,
    )

class DebugEarningsNewsRequest(BaseModel):
    symbol: str
    visual_truth: str
    headline_text: str | None = None
    price_series: list[float] = []


class DebugEarningsNewsResponse(BaseModel):
    news_event_id: UUID
    ai_decision_event_id: UUID
    trade_intent_event_id: UUID | None = None
    correlation_id: UUID


@router.post("/debug/earnings_news")
async def debug_earnings_news(req: DebugEarningsNewsRequest) -> DebugEarningsNewsResponse:
    correlation_id = uuid4()

    news_payload = _AnyPayload(
        {
            "news_id": f"EARN_{req.symbol}_{int(datetime.now(timezone.utc).timestamp())}",
            "variant_id": "root",
            "kind": "EARNINGS",
            "visual_truth": req.visual_truth,
            "original_image_uri": "debug://earnings",
            "initial_text": req.headline_text or "",
            "created_at": datetime.now(timezone.utc),
        }
    )

    news_envelope = EventEnvelope[
        _AnyPayload
    ](
        event_type=EventType.NEWS_CREATED,
        correlation_id=correlation_id,
        actor=EventActor(agent_id="debug"),
        payload=news_payload,
    )
    news_json = EventEnvelopeJson.from_envelope(news_envelope)
    _event_store.append(news_json)
    await hub.broadcast_many(["events"], news_json.model_dump())

    decision_json, trade_json = run_commonbot_for_earnings(
        symbol=req.symbol,
        visual_truth=req.visual_truth,
        price_series=req.price_series,
        bot_id="commonbot:baseline",
        correlation_id=correlation_id,
    )

    _event_store.append(decision_json)
    await hub.broadcast_many(["events", str(EventType.AI_COMMONBOT_DECISION)], decision_json.model_dump())

    trade_event_id: UUID | None = None
    if trade_json is not None:
        _event_store.append(trade_json)
        await hub.broadcast_many(["events", str(EventType.TRADE_INTENT_SUBMITTED)], trade_json.model_dump())
        trade_event_id = trade_json.event_id

    # Bot 真实下单：对 BUY/SELL 决策，用 bot 账户提交限价单进入撮合。
    action = (decision_json.payload or {}).get("action")
    confidence = float((decision_json.payload or {}).get("confidence") or 0.0)
    if action in {"BUY", "SELL"} and req.price_series:
        last_price = req.price_series[-1]
        eps = 0.001
        order_price = last_price * (1 + eps) if action == "BUY" else last_price * (1 - eps)

        # 简单规则：高置信度使用机构账户，低置信度使用散户账户。
        bot_account = "bot:inst:1" if confidence >= 0.7 else "bot:ret:1"
        qty = 50.0 if bot_account.startswith("bot:inst") else 5.0

        try:
            submit_limit_order(
                account_id=bot_account,
                symbol=req.symbol,
                side=action,
                price=float(order_price),
                quantity=float(qty),
            )
        except ValueError:
            # 资产不足时忽略，不影响接口返回。
            pass

    return DebugEarningsNewsResponse(
        news_event_id=news_json.event_id,
        ai_decision_event_id=decision_json.event_id,
        trade_intent_event_id=trade_event_id,
        correlation_id=correlation_id,
    )


class DebugExecuteTradeRequest(BaseModel):
    buy_account_id: str
    sell_account_id: str
    symbol: str
    price: float
    quantity: float


class DebugExecuteTradeResponse(BaseModel):
    event_id: UUID
    correlation_id: UUID


@router.post("/debug/execute_trade")
async def debug_execute_trade(req: DebugExecuteTradeRequest) -> DebugExecuteTradeResponse:
    correlation_id = uuid4()
    now = datetime.now(timezone.utc)

    # Ensure accounts exist (as user accounts by default)
    create_account(req.buy_account_id, owner_type="user")
    create_account(req.sell_account_id, owner_type="user")

    payload = _AnyPayload(
        {
            "buy_account_id": req.buy_account_id,
            "sell_account_id": req.sell_account_id,
            "symbol": req.symbol,
            "price": req.price,
            "quantity": req.quantity,
            "executed_at": now,
        }
    )

    envelope = EventEnvelope[
        _AnyPayload
    ](
        event_type=EventType.TRADE_EXECUTED,
        correlation_id=correlation_id,
        actor=EventActor(agent_id="debug:settlement"),
        payload=payload,
    )
    event_json = EventEnvelopeJson.from_envelope(envelope)

    # Apply ledger update; 璐︽湰鏍￠獙澶辫触鏃惰繑鍥?400锛岃€屼笉鏄?500
    try:
        apply_trade_executed(
            buy_account_id=req.buy_account_id,
            sell_account_id=req.sell_account_id,
            symbol=req.symbol,
            price=req.price,
            quantity=req.quantity,
            event_id=str(event_json.event_id),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    record_trade(
        symbol=req.symbol,
        price=float(req.price),
        quantity=float(req.quantity),
        occurred_at=now,
        event_id=str(event_json.event_id),
    )

    _event_store.append(event_json)
    await hub.broadcast_many(["events", str(EventType.TRADE_EXECUTED)], event_json.model_dump())

    return DebugExecuteTradeResponse(event_id=event_json.event_id, correlation_id=correlation_id)


class MarketQuoteResponse(BaseModel):
    symbol: str
    last_price: float | None
    prev_price: float | None
    change_pct: float | None
    ma_5: float | None
    ma_20: float | None
    vol_20: float | None
    listing_price: float | None = None
    day_open: float | None = None
    day_amplitude_pct: float | None = None
    sector: str = ""
    status: str = "TRADABLE"
    high_24h: float | None = None
    low_24h: float | None = None
    volume_24h: float | None = None


@router.get("/market/symbols")
async def get_market_symbols() -> list[str]:
    from ifrontier.infra.sqlite.securities import list_securities
    secs = list_securities()
    return [s.symbol for s in secs]


@router.get("/market/quote/{symbol}")
async def market_quote(symbol: str) -> MarketQuoteResponse:
    q = get_quote(symbol)
    return MarketQuoteResponse(
        symbol=q.symbol,
        last_price=q.last_price,
        prev_price=q.prev_price,
        change_pct=q.change_pct,
        ma_5=q.ma_5,
        ma_20=q.ma_20,
        vol_20=q.vol_20,
        listing_price=q.listing_price,
        day_open=q.day_open,
        day_amplitude_pct=q.day_amplitude_pct,
        sector=q.sector,
        status=q.status,
        high_24h=q.high_24h,
        low_24h=q.low_24h,
        volume_24h=q.volume_24h,
    )


class MarketSummaryResponse(BaseModel):
    total_turnover: float
    total_trades: int
    top_gainers: List[Dict[str, Any]]
    top_losers: List[Dict[str, Any]]
    active_symbols: List[Dict[str, Any]]
    refreshed_at: datetime


@router.get("/market/summary")
async def market_summary() -> MarketSummaryResponse:
    from ifrontier.services.market_analytics import get_market_summary
    s = get_market_summary()
    return MarketSummaryResponse(
        total_turnover=s.total_turnover,
        total_trades=s.total_trades,
        top_gainers=s.top_gainers,
        top_losers=s.top_losers,
        active_symbols=s.active_symbols,
        refreshed_at=s.refreshed_at,
    )


class MarketSeriesResponse(BaseModel):
    symbol: str
    prices: list[float]


@router.get("/market/series/{symbol}")
async def market_series(symbol: str, limit: int = 200) -> MarketSeriesResponse:
    prices = get_price_series(symbol=symbol, limit=limit)
    return MarketSeriesResponse(symbol=symbol, prices=prices)


class MarketCandleItem(BaseModel):
    bucket_start: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    vwap: float
    trades: int


class MarketCandlesResponse(BaseModel):
    symbol: str
    interval_seconds: int
    candles: list[MarketCandleItem]


@router.get("/market/candles/{symbol}")
async def market_candles(
    symbol: str, interval_seconds: int = 60, limit: int = 200
) -> MarketCandlesResponse:
    try:
        candles = get_candles(symbol=symbol, interval_seconds=interval_seconds, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return MarketCandlesResponse(
        symbol=symbol,
        interval_seconds=int(interval_seconds),
        candles=[
            MarketCandleItem(
                bucket_start=c.bucket_start,
                open=c.open,
                high=c.high,
                low=c.low,
                close=c.close,
                volume=c.volume,
                vwap=c.vwap,
                trades=c.trades,
            )
            for c in candles
        ],
    )


class AccountValuationResponse(BaseModel):
    account_id: str
    cash: float
    positions: Dict[str, float]
    equity_value: float
    total_value: float
    discount_factor: float
    prices: Dict[str, float | None]


@router.get("/accounts/{account_id}/valuation")
async def account_valuation(account_id: str, discount_factor: float = 1.0) -> AccountValuationResponse:
    try:
        v = value_account(account_id=str(account_id).lower(), discount_factor=discount_factor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AccountValuationResponse(
        account_id=v.account_id,
        cash=v.cash,
        positions=v.positions,
        equity_value=v.equity_value,
        total_value=v.total_value,
        discount_factor=v.discount_factor,
        prices=v.prices,
    )


class LedgerEntryResponse(BaseModel):
    entry_id: str
    account_id: str
    asset_type: str
    symbol: str
    delta: float
    event_id: str
    created_at: str


class AccountLedgerResponse(BaseModel):
    account_id: str
    items: List[LedgerEntryResponse]


@router.get("/accounts/{account_id}/ledger")
async def account_ledger(account_id: str, limit: int = 200, before: str | None = None) -> AccountLedgerResponse:
    rows = list_ledger_entries(account_id=str(account_id).lower(), limit=int(limit), before=before)
    return AccountLedgerResponse(
        account_id=str(account_id).lower(),
        items=[LedgerEntryResponse(**r) for r in rows],
    )


class MarketSessionResponse(BaseModel):
    enabled: bool
    phase: str
    game_day_index: int
    seconds_into_day: int
    seconds_per_game_day: int
    trading_seconds: int
    closing_buffer_seconds: int


@router.get("/market/session")
async def market_session() -> MarketSessionResponse:
    cfg = load_game_time_config_from_env()
    snap = get_market_session(cfg=cfg)
    return MarketSessionResponse(
        enabled=bool(snap.enabled),
        phase=snap.phase.value,
        game_day_index=int(snap.game_day_index),
        seconds_into_day=int(snap.seconds_into_day),
        seconds_per_game_day=int(snap.seconds_per_game_day),
        trading_seconds=int(snap.trading_seconds),
        closing_buffer_seconds=int(snap.closing_buffer_seconds),
    )


class DebugSubmitOrderRequest(BaseModel):
    account_id: str
    symbol: str
    side: str
    price: float
    quantity: float


class DebugSubmitOrderResponse(BaseModel):
    order_id: str


@router.post("/debug/submit_order")
async def debug_submit_order(req: DebugSubmitOrderRequest) -> DebugSubmitOrderResponse:
    # 杩欓噷鍙槸闄愪环鍗曟彁浜ゅ叆鍙ｏ紝瀹為檯鎾悎鍜岃璐︾敱 MatchingEngine + SQLite 璐︽湰澶勭悊
    try:
        order_id, _matches = submit_limit_order(
        account_id=req.account_id.lower(),
        symbol=req.symbol,
        side=req.side,
        price=req.price,
        quantity=req.quantity,
    )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return DebugSubmitOrderResponse(order_id=order_id)


class CreatePlayerRequest(BaseModel):
    player_id: str
    initial_cash: float | None = None
    caste_id: str | None = None


class CreatePlayerResponse(BaseModel):
    account_id: str
    cash: float


@router.post("/debug/create_player")
async def create_player(req: CreatePlayerRequest) -> CreatePlayerResponse:
    account_id = f"user:{str(req.player_id).lower()}"
    # 如果提供 caste_id，优先使用阶级配置；否则回退到显式 initial_cash 或 0。
    initial_cash = 0.0
    positions: Dict[str, float] = {}
    caste_id = req.caste_id

    if caste_id is not None:
        cfg = get_caste_config(caste_id)
        if cfg is not None:
            initial_cash = cfg.initial_cash
            positions = cfg.initial_positions
    if req.initial_cash is not None:
        initial_cash = req.initial_cash

    create_account(account_id, owner_type="user", initial_cash=float(initial_cash), caste_id=caste_id)

    if positions:
        conn = get_connection()
        with conn:
            for symbol, qty in positions.items():
                conn.execute(
                    "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?) "
                    "ON CONFLICT(account_id, symbol) DO UPDATE SET quantity = quantity + excluded.quantity",
                    (account_id, symbol, qty),
                )
    snap = get_snapshot(account_id)
    return CreatePlayerResponse(account_id=snap.account_id, cash=snap.cash)


class PlayerLimitOrderRequest(BaseModel):
    player_id: str
    symbol: str
    side: str
    price: float
    quantity: float


class PlayerOrderResponse(BaseModel):
    order_id: str


class OrderBookEntryResponse(BaseModel):
    order_id: str
    account_id: str
    price: float
    quantity_remaining: float
    created_at: str


class OrderBookResponse(BaseModel):
    symbol: str
    bids: List[OrderBookEntryResponse]
    asks: List[OrderBookEntryResponse]


class MyOpenOrderResponse(BaseModel):
    order_id: str
    symbol: str
    side: str
    price: float
    quantity_remaining: float
    created_at: str


class MyOpenOrdersListResponse(BaseModel):
    items: List[MyOpenOrderResponse]


@router.post("/orders/limit")
async def submit_player_limit_order(req: PlayerLimitOrderRequest) -> PlayerOrderResponse:
    account_id = f"user:{str(req.player_id).lower()}"
    assert_player_can_act(account_id)
    try:
        order_id, matches = submit_limit_order(
            account_id=account_id,
            symbol=req.symbol,
            side=req.side,
            price=float(req.price),
            quantity=float(req.quantity),
        )
        # 骞挎挱鎴愪氦浜嬩欢
        for m in matches:
            ev = m.executed_event.model_dump()
            chs = ["events"]
            et = ev.get("event_type")
            if et:
                chs.append(str(et))
            await hub.broadcast_many(chs, ev)

        return PlayerOrderResponse(order_id=order_id)
    except Exception as exc:
        _log.warning("Failed to submit limit order: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/orders/book/{symbol}")
async def get_order_book(symbol: str, limit: int = 20) -> OrderBookResponse:
    try:
        bids = list_open_orders(symbol=symbol, side="BUY", limit=limit)
        asks = list_open_orders(symbol=symbol, side="SELL", limit=limit)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return OrderBookResponse(
        symbol=symbol,
        bids=[
            OrderBookEntryResponse(
                order_id=o.order_id,
                account_id=o.account_id,
                price=o.price,
                quantity_remaining=o.quantity_remaining,
                created_at=o.created_at,
            )
            for o in bids
        ],
        asks=[
            OrderBookEntryResponse(
                order_id=o.order_id,
                account_id=o.account_id,
                price=o.price,
                quantity_remaining=o.quantity_remaining,
                created_at=o.created_at,
            )
            for o in asks
        ],
    )


@router.get("/orders/open/{player_id}")
async def get_my_open_orders(player_id: str, symbol: str | None = None, limit: int = 50) -> MyOpenOrdersListResponse:
    account_id = f"user:{str(player_id).lower()}"
    try:
        rows = list_open_orders_by_account(account_id=account_id, symbol=symbol, limit=limit)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return MyOpenOrdersListResponse(
        items=[
            MyOpenOrderResponse(
                order_id=o.order_id,
                symbol=o.symbol,
                side=o.side,
                price=o.price,
                quantity_remaining=o.quantity_remaining,
                created_at=o.created_at,
            )
            for o in rows
        ]
    )


class PlayerCancelOrderRequest(BaseModel):
    player_id: str


@router.post("/orders/{order_id}/cancel")
async def cancel_player_order(order_id: str, req: PlayerCancelOrderRequest) -> None:
    account_id = f"user:{str(req.player_id).lower()}"
    assert_player_can_act(account_id)
    try:
        ok = cancel_order(order_id=order_id, account_id=account_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail="open order not found")


class PlayerMarketOrderRequest(BaseModel):
    player_id: str
    symbol: str
    side: str
    quantity: float


@router.post("/orders/market")
async def submit_player_market_order(req: PlayerMarketOrderRequest) -> None:
    account_id = f"user:{str(req.player_id).lower()}"
    assert_player_can_act(account_id)
    try:
        q = float(req.quantity)
        if q <= 0:
            raise ValueError("Quantity must be positive")

        matches = submit_market_order(
            account_id=account_id,
            symbol=req.symbol,
            side=req.side,
            quantity=q,
        )
        # 骞挎挱鎴愪氦浜嬩欢
        for m in matches:
            ev = m.executed_event.model_dump()
            chs = ["events"]
            et = ev.get("event_type")
            if et:
                chs.append(str(et))
            await hub.broadcast_many(chs, ev)
    except Exception as exc:
        _log.warning("Failed to submit market order for %s: %s", req.symbol, exc)
        raise HTTPException(status_code=400, detail=str(exc))


class PlayerAccountResponse(BaseModel):
    account_id: str
    cash: float
    positions: Dict[str, float]
    caste_id: str | None = None


_ONBOARDING_TEST_FUNDING_ENV = "IF_ONBOARDING_TEST_FUNDING"


def _onboarding_test_funding_enabled() -> bool:
    """Controlled test-only switch allowing explicit bootstrap funding."""
    raw = str(os.getenv(_ONBOARDING_TEST_FUNDING_ENV) or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _onboarding_explicit_funding_allowed(request: Request | None = None) -> bool:
    """Explicit bootstrap funding is only allowed by controlled test config or admin."""
    if _onboarding_test_funding_enabled():
        return True
    if request is None:
        return False
    from ifrontier.services.auth import admin_authorized

    return admin_authorized({str(k).lower(): str(v) for k, v in request.headers.items()})


def _canonical_onboarding_player(value: Any) -> tuple[str, str]:
    """Validate/normalize a player id for onboarding and return ``(plain, account_id)``."""
    from ifrontier.services.auth import is_reserved_identity

    raw = str(value or "").strip()
    if not raw or len(raw) > 128 or any(
        ch.isspace() or ch in "/\\\x00" or ord(ch) < 32 for ch in raw
    ):
        raise HTTPException(status_code=400, detail="player_id is invalid")
    plain = raw
    if plain.lower().startswith("user:"):
        plain = plain[len("user:") :].strip()
    if not plain or any(
        ch.isspace() or ch in "/\\\x00" or ord(ch) < 32 for ch in plain
    ):
        raise HTTPException(status_code=400, detail="player_id is invalid")
    account_id = f"user:{plain.lower()}"
    if (
        is_reserved_identity(raw)
        or is_reserved_identity(plain)
        or is_reserved_identity(account_id)
    ):
        raise HTTPException(status_code=403, detail="this identity is reserved")
    return plain, account_id


def _onboarding_policy_for_room(
    room_id: str | None = None,
) -> tuple[str, tuple[str, ...], Dict[str, float]]:
    """Effective server-authoritative onboarding rules for the current room."""
    from ifrontier.domain.players import caste as caste_rules
    from ifrontier.infra.sqlite.db import room_id_var

    rid = str(room_id if room_id is not None else room_id_var.get() or "default")
    meta = load_room_meta(rid)
    settings = meta.game_settings if meta is not None else None
    try:
        return caste_rules.resolve_onboarding_policy(
            mode=(settings.onboarding_mode if settings is not None else None),
            allowed_castes=(
                settings.onboarding_allowed_castes if settings is not None else None
            ),
            weights=(settings.onboarding_caste_weights if settings is not None else None),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"invalid onboarding configuration: {exc}"
        ) from exc


def _onboarding_existing_access_ok(
    request: Request | None,
    *,
    plain: str,
    account_id: str,
) -> bool:
    """Authorize bootstrap access to an already-existing player account.

    Formal rooms keep first-time onboarding public, but an existing account's
    snapshot may only be requested with a valid token for that same actor in
    this room.  Cross-room, missing, invalid or other-player tokens fail
    (401/403).  Controlled test funding / admin paths may bypass for fixtures.
    """
    if _onboarding_explicit_funding_allowed(request):
        return True
    from ifrontier.infra.sqlite.db import room_id_var
    from ifrontier.services.auth import same_actor, token_from_headers, verify_token

    headers = (
        {str(k).lower(): str(v) for k, v in request.headers.items()}
        if request is not None
        else {}
    )
    token = token_from_headers(headers)
    actor = verify_token(token, str(room_id_var.get() or "default")) if token else None
    if actor is None:
        raise HTTPException(
            status_code=401,
            detail="existing player bootstrap requires a valid player token for this room",
        )
    if not same_actor(actor, plain) or not same_actor(actor, account_id):
        raise HTTPException(
            status_code=403, detail="player token does not match player_id"
        )
    return True


class PlayerBootstrapRequest(BaseModel):
    player_id: str
    initial_cash: float | None = None
    caste_id: str | None = None


async def _warm_player_bootstrap_data(*, player_id: str, account_id: str, preferred_symbols: list[str] | None = None) -> None:
    try:
        from ifrontier.infra.sqlite.securities import list_securities

        def _run_warmup() -> None:
            # 确保玩家（含 AI 托管玩家）在新闻用户表中，否则收不到新闻投递
            # 无法产生新闻驱动的交易决策。幂等：INSERT OR IGNORE。
            try:
                from ifrontier.infra.sqlite.news import create_user as news_create_user
                news_create_user(player_id)
            except Exception:
                pass

            value_account(account_id=account_id, discount_factor=1.0)
            get_market_session()
            get_market_trends(symbols=[])

            symbols: list[str] = []
            seen: set[str] = set()
            for sym in list(preferred_symbols or []):
                ss = str(sym or "").strip().upper()
                if ss and ss not in seen:
                    seen.add(ss)
                    symbols.append(ss)

            try:
                snap = get_snapshot(account_id)
                for sym in (snap.positions or {}).keys():
                    ss = str(sym or "").strip().upper()
                    if ss and ss not in seen:
                        seen.add(ss)
                        symbols.append(ss)
            except Exception:
                pass

            try:
                tradable = list_securities(status="TRADABLE")
            except Exception:
                tradable = []

            for sec in tradable[:6]:
                ss = str(sec.symbol or "").strip().upper()
                if ss and ss not in seen:
                    seen.add(ss)
                    symbols.append(ss)

            for sym in symbols[:8]:
                get_quote(sym)

        await run_in_threadpool(_run_warmup)
    except Exception as exc:
        _log.debug("Bootstrap warmup skipped for %s: %s", player_id, exc)


@router.post("/players/bootstrap")
async def players_bootstrap(req: PlayerBootstrapRequest, request: Request = None) -> PlayerAccountResponse:
    import math

    from ifrontier.domain.players import caste as caste_rules
    from ifrontier.infra.sqlite.db import transaction

    plain, account_id = _canonical_onboarding_player(req.player_id)
    mode, allowed_castes, caste_weights = _onboarding_policy_for_room()

    # First-time onboarding stays public, but an existing account's snapshot
    # may only be read with a valid same-actor token for this room (or the
    # controlled test/admin funding override).  Check access before validating
    # client fields so anonymous probes cannot read balances or turn a replay
    # into another asset grant.
    try:
        existing_snap = get_snapshot(account_id)
    except ValueError:
        existing_snap = None
    if existing_snap is not None:
        _onboarding_existing_access_ok(request, plain=plain, account_id=account_id)

    raw_caste = req.caste_id
    requested_caste = str(raw_caste).strip().upper() if raw_caste is not None else ""
    requested_caste = requested_caste or None
    if requested_caste is not None:
        if mode == "draw":
            raise HTTPException(
                status_code=400,
                detail="caste is server-drawn in this room; client caste_id is not accepted",
            )
        if caste_rules.get_caste_config(requested_caste) is None:
            raise HTTPException(status_code=400, detail=f"unknown caste_id: {req.caste_id}")
        if requested_caste not in allowed_castes:
            raise HTTPException(
                status_code=400,
                detail=f"caste_id {requested_caste} is not allowed in this room",
            )
        if (
            existing_snap is not None
            and existing_snap.caste_id is not None
            and str(existing_snap.caste_id).upper() != requested_caste
        ):
            raise HTTPException(
                status_code=400,
                detail="caste_id cannot be changed for an already-onboarded account",
            )

    explicit_funding = req.initial_cash is not None
    if explicit_funding:
        if not _onboarding_explicit_funding_allowed(request):
            raise HTTPException(
                status_code=400,
                detail="explicit initial_cash is not allowed in formal onboarding",
            )
        if not math.isfinite(float(req.initial_cash)) or float(req.initial_cash) < 0:
            raise HTTPException(
                status_code=400, detail="initial_cash must be a finite non-negative number"
            )

    def _pick_caste():
        if requested_caste is not None:
            return caste_rules.get_caste_config(requested_caste)
        return caste_rules.draw_onboarding_caste(
            allowed_castes=allowed_castes, weights=caste_weights
        )

    # One serialized transaction owns the existence check, draw and grant:
    # concurrent first-time requests converge on one funded account (never a
    # double grant), and repeat/bootstrap replay never tops up again.
    with transaction():
        try:
            snap = get_snapshot(account_id)
        except ValueError:
            snap = None
        if snap is None:
            cfg = _pick_caste()
            cash = float(req.initial_cash) if explicit_funding else float(cfg.initial_cash)
            create_account(
                account_id, owner_type="user", initial_cash=cash, caste_id=cfg.caste_id
            )
            if cfg.initial_positions:
                conn = get_connection()
                for symbol, qty in cfg.initial_positions.items():
                    conn.execute(
                        "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?) "
                        "ON CONFLICT(account_id, symbol) DO UPDATE SET quantity = quantity + excluded.quantity",
                        (account_id, symbol, qty),
                    )
            snap = get_snapshot(account_id)
        elif snap.caste_id is None:
            cfg = _pick_caste()
            conn = get_connection()
            if snap.cash == 0 and not snap.positions:
                # Empty legacy/placeholder account: complete onboarding once
                # with the server-chosen caste and its initial assets (or the
                # controlled explicit funding).
                cash = float(req.initial_cash) if explicit_funding else float(cfg.initial_cash)
                conn.execute(
                    "UPDATE accounts SET caste_id = ?, cash = ? WHERE account_id = ?",
                    (cfg.caste_id, cash, account_id),
                )
                if cfg.initial_positions:
                    for symbol, qty in cfg.initial_positions.items():
                        conn.execute(
                            "INSERT INTO positions(account_id, symbol, quantity) VALUES (?, ?, ?) "
                            "ON CONFLICT(account_id, symbol) DO UPDATE SET quantity = quantity + excluded.quantity",
                            (account_id, symbol, qty),
                        )
            else:
                # A legacy pre-funded account without caste only receives a
                # server-assigned caste; bootstrap never adds assets to it.
                conn.execute(
                    "UPDATE accounts SET caste_id = ? WHERE account_id = ?",
                    (cfg.caste_id, account_id),
                )
            snap = get_snapshot(account_id)

    asyncio.create_task(
        _warm_player_bootstrap_data(
            player_id=str(plain),
            account_id=account_id,
            preferred_symbols=list((snap.positions or {}).keys()),
        )
    )

    # 同步注册新闻用户（幂等），确保 AI 托管玩家能收到新闻投递。
    # 托管代理使用无前缀 user_id（如 ai:trader_1）读取收件箱。
    try:
        from ifrontier.infra.sqlite import news as news_db
        news_db.create_user(str(req.player_id))
    except Exception:
        pass
    # 确保 SQLite 中存在该玩家 User 记录，供新闻传播使用。
    # 同时注册无前缀 player_id（AI 托管代理读取收件箱用）与带前缀账户。
    try:
        from ifrontier.infra.sqlite import news as news_db
        news_db.create_user(str(req.player_id))
        news_db.create_user(account_id)
    except Exception:
        pass

    return PlayerAccountResponse(
        account_id=snap.account_id,
        cash=snap.cash,
        positions=snap.positions,
        caste_id=snap.caste_id,
    )


@router.get("/players/{player_id}/account")
async def get_player_account(player_id: str) -> PlayerAccountResponse:
    # Read-only view: never create placeholder accounts on GET (that would
    # leave an anonymous zero-cash account and complicate onboarding/replays).
    raw = str(player_id or "").strip()
    plain = raw[len("user:") :] if raw.lower().startswith("user:") else raw
    if not plain:
        raise HTTPException(status_code=404, detail="player account not found")
    account_id = f"user:{plain.lower()}"
    try:
        snap = get_snapshot(account_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="player account not found")
    return PlayerAccountResponse(
        account_id=snap.account_id, 
        cash=snap.cash, 
        positions=snap.positions,
        caste_id=snap.caste_id
    )


# ── 房间加入端点：服务端权威判断玩家入局状态 ──

class RoomJoinRequest(BaseModel):
    player_id: str

class RoomJoinResponse(BaseModel):
    status: str          # "needs_onboarding" | "already_onboarded"
    caste_id: str | None = None


@router.post("/rooms/join")
async def room_join(req: RoomJoinRequest) -> RoomJoinResponse:
    """服务端权威判断玩家是否需要入局抽签。

    - 如果该房间 DB 中已存在该玩家的账户且有 caste_id → already_onboarded
    - 否则 → needs_onboarding
    """
    plain, account_id = _canonical_onboarding_player(req.player_id)
    try:
        snap = get_snapshot(account_id)
        if snap.caste_id:
            # Public onboarding probe: status/caste only, never balances or
            # positions (those belong to the authenticated account view).
            return RoomJoinResponse(
                status="already_onboarded",
                caste_id=snap.caste_id,
            )
    except ValueError:
        pass

    return RoomJoinResponse(status="needs_onboarding")


class ContractParty(BaseModel):
    party_id: str
    role: str


def _normalize_contract_party_ids(parties: List[Any]) -> List[str]:
    out: List[str] = []
    for p in list(parties or []):
        if isinstance(p, ContractParty):
            out.append(str(p.party_id))
        elif isinstance(p, dict):
            pid = p.get("party_id")
            if pid is not None:
                out.append(str(pid))
        else:
            out.append(str(p))
    return out

class ContractCreateRequest(BaseModel):
    actor_id: str
    kind: str
    title: str
    terms: Dict[str, Any]
    parties: List[Any]
    required_signers: list[str]
    participation_mode: str | None = None
    invited_parties: list[str] | None = None
    trigger_policy: Dict[str, Any] | None = None


class ContractCreateResponse(BaseModel):
    contract_id: str


class ContractAgentDraftRequest(BaseModel):
    actor_id: str
    natural_language: str


class ContractAgentDraftResponse(BaseModel):
    draft_id: str
    template_id: str
    contract_create: Dict[str, Any]
    explanation: str
    questions: list[str]
    risk_rating: str


@router.post("/contract-agent/draft")
async def contract_agent_draft(req: ContractAgentDraftRequest) -> ContractAgentDraftResponse:
    try:
        res = await run_in_threadpool(
            _contract_agent.draft,
            actor_id=req.actor_id,
            natural_language=req.natural_language,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    from ifrontier.domain.events.payloads import AiContractDraftedPayload

    payload = AiContractDraftedPayload(
        draft_id=str(res.draft_id),
        requester_user_id=str(req.actor_id),
        natural_language=str(req.natural_language),
        python_preview=json.dumps(res.contract_create, ensure_ascii=False),
        risk_rating=str(res.risk_rating),
        drafted_at=datetime.now(timezone.utc),
    )
    env = EventEnvelope[AiContractDraftedPayload](
        event_type=EventType.AI_CONTRACT_DRAFTED,
        correlation_id=uuid4(),
        actor=EventActor(user_id=req.actor_id),
        payload=payload,
    )
    
    ev_json = EventEnvelopeJson.from_envelope(env)
    _event_store.append(ev_json)
    await hub.broadcast_many(["events", str(EventType.AI_CONTRACT_DRAFTED)], ev_json.model_dump())

    return ContractAgentDraftResponse(
        draft_id=str(res.draft_id),
        template_id=str(res.template_id),
        contract_create=dict(res.contract_create),
        explanation=str(res.explanation),
        questions=list(res.questions),
        risk_rating=str(res.risk_rating),
    )


class ContractAgentAppendEditRequest(BaseModel):
    actor_id: str
    base_contract_create: Dict[str, Any]
    instruction: str


@router.post("/contract-agent/append_edit")
async def contract_agent_append_edit(req: ContractAgentAppendEditRequest) -> ContractAgentDraftResponse:
    try:
        await run_in_threadpool(
            _contract_agent.append_edit_context,
            actor_id=req.actor_id,
            base_contract_create=req.base_contract_create,
            instruction=req.instruction,
        )
        res = await run_in_threadpool(
            _contract_agent.draft,
            actor_id=req.actor_id,
            natural_language=req.instruction,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return ContractAgentDraftResponse(
        draft_id=str(res.draft_id),
        template_id=str(res.template_id),
        contract_create=dict(res.contract_create),
        explanation=str(res.explanation),
        questions=list(res.questions),
        risk_rating=str(res.risk_rating),
    )


class ContractAgentAuditRequest(BaseModel):
    actor_id: str
    contract_id: str
    force: bool = False


class ContractAgentAuditResponse(BaseModel):
    audit_id: str
    contract_id: str
    summary: str
    issues: list[str]
    questions: list[str]
    risk_rating: str


@router.post("/contract-agent/audit")
async def contract_agent_audit(req: ContractAgentAuditRequest) -> ContractAgentAuditResponse:
    try:
        from ifrontier.infra.sqlite import contracts as contracts_db

        record = contracts_db.get_contract_as_dict(req.contract_id)

        if not record:
            raise HTTPException(status_code=404, detail="contract not found")

        snapshot: Dict[str, Any] = dict(record)
        try:
            snapshot["terms"] = json.loads(snapshot.get("terms_json") or "{}")
        except Exception:
            snapshot["terms"] = {}

        audit = await run_in_threadpool(
            _contract_agent.audit_contract,
            actor_id=req.actor_id,
            contract_id=req.contract_id,
            contract_snapshot=snapshot,
            force=bool(req.force),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return ContractAgentAuditResponse(
        audit_id=str(audit.audit_id),
        contract_id=str(audit.contract_id),
        summary=str(audit.summary),
        issues=list(audit.issues),
        questions=list(audit.questions),
        risk_rating=str(audit.risk_rating),
    )


class ContractAgentContextResponse(BaseModel):
    actor_id: str
    context: Dict[str, Any]


@router.get("/contract-agent/context/{actor_id}")
async def contract_agent_get_context(actor_id: str) -> ContractAgentContextResponse:
    ctx = _contract_agent.get_context(actor_id=actor_id)
    return ContractAgentContextResponse(actor_id=actor_id, context=ctx)


@router.post("/contract-agent/context/{actor_id}/clear")
async def contract_agent_clear_context(actor_id: str) -> None:
    _contract_agent.clear_context(actor_id=actor_id)


class ChatIntroFeeQuoteRequest(BaseModel):
    rich_user_id: str
    fee_cash: float = 1000.0
    actor_id: str


class ChatIntroFeeQuoteResponse(BaseModel):
    event_id: UUID
    correlation_id: UUID | None


@router.post("/chat/intro-fee/quote")
async def chat_intro_fee_quote(req: ChatIntroFeeQuoteRequest) -> ChatIntroFeeQuoteResponse:
    try:
        event_json = _get_room_chat_service().set_intro_fee_quote(
            rich_user_id=req.rich_user_id,
            fee_cash=req.fee_cash,
            actor_id=req.actor_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    dumped = event_json.model_dump()
    await hub.broadcast_many(["events", str(event_json.event_type)], dumped)
    return ChatIntroFeeQuoteResponse(event_id=event_json.event_id, correlation_id=event_json.correlation_id)


class ChatOpenPmRequest(BaseModel):
    requester_id: str
    target_id: str


class ChatOpenPmResponse(BaseModel):
    thread_id: str
    paid_intro_fee: bool
    intro_fee_cash: float


@router.post("/chat/pm/open")
async def chat_open_pm(req: ChatOpenPmRequest) -> ChatOpenPmResponse:
    try:
        result, events = _get_room_chat_service().open_pm(requester_id=req.requester_id, target_id=req.target_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return ChatOpenPmResponse(
        thread_id=result.thread_id,
        paid_intro_fee=bool(result.paid_intro_fee),
        intro_fee_cash=float(result.intro_fee_cash),
    )


class ChatSendMessageRequest(BaseModel):
    sender_id: str
    message_type: str = "TEXT"
    content: str = ""
    payload: Dict[str, Any] = {}
    anonymous: bool = False
    alias: str | None = None


class ChatSendMessageResponse(BaseModel):
    event_id: UUID
    correlation_id: UUID | None


@router.post("/chat/public/send")
async def chat_public_send(req: ChatSendMessageRequest) -> ChatSendMessageResponse:
    try:
        event_json = _get_room_chat_service().send_public_message(
            sender_id=req.sender_id,
            message_type=req.message_type,
            content=req.content,
            payload=req.payload,
            anonymous=bool(req.anonymous),
            alias=req.alias,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    dumped = event_json.model_dump()
    await hub.broadcast_many(["events", str(event_json.event_type), "chat.public.global"], dumped)
    return ChatSendMessageResponse(event_id=event_json.event_id, correlation_id=event_json.correlation_id)


class ChatSendPmMessageRequest(ChatSendMessageRequest):
    thread_id: str


@router.post("/chat/pm/send")
async def chat_pm_send(req: ChatSendPmMessageRequest) -> ChatSendMessageResponse:
    try:
        event_json = _get_room_chat_service().send_pm_message(
            thread_id=req.thread_id,
            sender_id=req.sender_id,
            message_type=req.message_type,
            content=req.content,
            payload=req.payload,
            anonymous=bool(req.anonymous),
            alias=req.alias,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return ChatSendMessageResponse(event_id=event_json.event_id, correlation_id=event_json.correlation_id)


class ChatMessageResponse(BaseModel):
    message_id: str
    thread_id: str
    sender_id: str | None
    sender_display: str
    message_type: str
    content: str
    payload: Dict[str, Any]
    created_at: str


class ChatListMessagesResponse(BaseModel):
    items: list[ChatMessageResponse]


@router.get("/chat/public/messages")
async def chat_public_messages(limit: int = 50, before: str | None = None) -> ChatListMessagesResponse:
    items = _get_room_chat_service().list_public_messages(limit=limit, before=before)
    out: list[ChatMessageResponse] = []
    for m in items:
        anon = bool((m.payload or {}).get("anonymous"))
        sender_display = str((m.payload or {}).get("sender_display") or (m.sender_id if not anon else "Anonymous"))
        out.append(
            ChatMessageResponse(
                message_id=m.message_id,
                thread_id=m.thread_id,
                sender_id=None if anon else m.sender_id,
                sender_display=sender_display,
                message_type=m.message_type,
                content=m.content,
                payload=m.payload,
                created_at=m.created_at,
            )
        )
    return ChatListMessagesResponse(items=out)


@router.get("/chat/pm/{thread_id}/messages")
async def chat_pm_messages(thread_id: str, limit: int = 50, before: str | None = None) -> ChatListMessagesResponse:
    items = _get_room_chat_service().list_pm_messages(thread_id=thread_id, limit=limit, before=before)
    out: list[ChatMessageResponse] = []
    for m in items:
        anon = bool((m.payload or {}).get("anonymous"))
        sender_display = str((m.payload or {}).get("sender_display") or (m.sender_id if not anon else "Anonymous"))
        out.append(
            ChatMessageResponse(
                message_id=m.message_id,
                thread_id=m.thread_id,
                sender_id=None if anon else m.sender_id,
                sender_display=sender_display,
                message_type=m.message_type,
                content=m.content,
                payload=m.payload,
                created_at=m.created_at,
            )
        )
    return ChatListMessagesResponse(items=out)


class ChatThreadResponse(BaseModel):
    thread_id: str
    kind: str
    participant_a: str
    participant_b: str
    status: str
    created_at: str


class ChatListThreadsResponse(BaseModel):
    items: list[ChatThreadResponse]


@router.get("/chat/threads/{user_id}")
async def chat_list_threads(user_id: str, limit: int = 200) -> ChatListThreadsResponse:
    items = _get_room_chat_service().list_threads(user_id=user_id, limit=limit)
    return ChatListThreadsResponse(items=[ChatThreadResponse(**t.__dict__) for t in items])


class WealthPublicRefreshResponse(BaseModel):
    public_count: int
    event_id: UUID
    correlation_id: UUID | None


@router.post("/wealth/public/refresh")
async def wealth_public_refresh() -> WealthPublicRefreshResponse:
    public_count, event_json = _get_room_chat_service().refresh_public_wealth_top10()
    await hub.broadcast_many(["events", str(event_json.event_type)], event_json.model_dump())
    return WealthPublicRefreshResponse(
        public_count=int(public_count),
        event_id=event_json.event_id,
        correlation_id=event_json.correlation_id,
    )


class WealthPublicResponse(BaseModel):
    user_id: str
    public_total_value: float | None


@router.get("/wealth/public/{user_id}")
async def wealth_public_get(user_id: str) -> WealthPublicResponse:
    v = _get_room_chat_service().get_public_total_value(user_id=user_id)
    return WealthPublicResponse(user_id=user_id, public_total_value=v)


@router.post("/contracts/create")
async def contract_create(req: ContractCreateRequest) -> ContractCreateResponse:
    assert_player_can_act(req.actor_id)
    try:
        party_ids = _normalize_contract_party_ids(req.parties)
        contract_id = _get_room_contract_service().create_contract(
            kind=req.kind,
            title=req.title,
            terms=req.terms,
            parties=party_ids,
            required_signers=req.required_signers,
            participation_mode=req.participation_mode,
            invited_parties=req.invited_parties,
            trigger_policy=req.trigger_policy,
            actor_id=req.actor_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ContractCreateResponse(contract_id=contract_id)


class PlayerListResponse(BaseModel):
    items: List[str]


@router.get("/players")
async def list_players(limit: int = 100) -> PlayerListResponse:
    """列出活跃玩家 ID，用于聊天 @ 提醒。"""
    try:
        conn = get_connection()
        rows = conn.execute(
            "SELECT account_id FROM accounts WHERE owner_type = 'user' LIMIT ?",
            (int(limit),),
        ).fetchall()
        items: List[str] = []
        for r in rows:
            try:
                account_id = str(r["account_id"])  # type: ignore[index]
            except Exception:
                account_id = str(r[0])
            if account_id.startswith("user:"):
                items.append(account_id[len("user:") :])
            else:
                items.append(account_id)
        return PlayerListResponse(items=items)
    except Exception:
        # 兜底：尝试从新闻用户表中取（可能为空）
        try:
            users_from_news = _get_room_news_service().list_users(limit=int(limit))
            # 返回 raw user_id（可能是 user:xxx），这里做一次归一化
            norm = [u[len("user:") :] if str(u).startswith("user:") else str(u) for u in users_from_news]
            return PlayerListResponse(items=norm)
        except Exception:
            return PlayerListResponse(items=[])


class ContractBriefResponse(BaseModel):
    contract_id: str
    title: str
    kind: str
    status: str
    created_at: str | None = None
    creator_id: str | None = None
    parties: List[str] = []
    required_signers: List[str] = []
    signatures: List[str] = []
    trigger_policy: Dict[str, Any] = {}


class ContractListResponse(BaseModel):
    items: List[ContractBriefResponse]


@router.get("/contracts/list")
async def list_contracts(
    actor_id: str | None = None,
    limit: int = 50,
    status: str | None = None,
) -> ContractListResponse:
    """列出当前玩家相关的合约，用于聊天引用。"""
    aid = actor_id
    if aid is not None:
        aid = str(aid)
        if ":" not in aid:
            aid = f"user:{aid}"
        aid = aid.lower()


    aid_plain: str | None = None
    if aid is not None and str(aid).startswith("user:"):
        aid_plain = str(aid)[len("user:") :].lower()


    st = status
    if st is not None:
        st = str(st).upper()
    try:
        from ifrontier.infra.sqlite import contracts as contracts_db

        records = contracts_db.list_contracts_by_actor(
            actor_id=aid,
            actor_id_plain=aid_plain,
            creator_id=aid,  # 显式传入 creator_id 进行检索
            status=st,
            limit=limit,
        )

        items = [
            ContractBriefResponse(
                contract_id=str(r.get("contract_id") or ""),
                title=str(r.get("title") or ""),
                kind=str(r.get("kind") or ""),
                status=str(r.get("status") or ""),
                created_at=str(r.get("created_at") or "") or None,
                creator_id=str(r.get("creator_id") or "") or None,
                parties=list(r.get("parties") or []),
                required_signers=list(r.get("required_signers") or []),
                signatures=list(r.get("signatures") or []),
                trigger_policy=dict(r.get("trigger_policy") or {}),
            )
            for r in records
            if (r.get("contract_id") is not None)
        ]
        return ContractListResponse(items=items)
    except Exception as exc:
        _log.exception("Failed to list contracts for actor_id=%s status=%s limit=%s", aid, st, limit)
        raise HTTPException(status_code=500, detail="Failed to list contracts") from exc


class ContractRuleEventItem(BaseModel):
    event_id: str
    occurred_at: str
    actor: Dict[str, Any] | None = None
    payload: Dict[str, Any]


class ContractRuleEventsResponse(BaseModel):
    items: List[ContractRuleEventItem]


@router.get("/contracts/{contract_id}/rule_events")
async def contract_rule_events(contract_id: str, request: Request, limit: int = 200) -> ContractRuleEventsResponse:
    try:
        events = _event_store.list_by_contract_id_and_type(
            contract_id=str(contract_id),
            event_type=str(EventType.CONTRACT_RULE_EXECUTED.value),
            limit=int(limit),
        )
    except Exception:
        return ContractRuleEventsResponse(items=[])

    # Resolve the observer from the authenticated session token.  In strict
    # auth mode the middleware has already verified the token and the contract
    # parties; in compatibility mode without a token we still redact private
    # account readings (observer=None withholds every private account value).
    from ifrontier.services.auth import token_from_headers, verify_token
    from ifrontier.services.explanations.access import redact_rule_executed_payload
    from ifrontier.infra.sqlite.db import room_id_var

    token = token_from_headers(dict(request.headers))
    observer = verify_token(token, room_id_var.get()) if token else None

    return ContractRuleEventsResponse(
        items=[
            ContractRuleEventItem(
                event_id=e.event_id,
                occurred_at=e.occurred_at,
                actor=e.actor,
                payload=redact_rule_executed_payload(
                    e.payload, observer, contract_id=str(contract_id)
                ),
            )
            for e in events
        ]
    )


class ContractBatchItem(BaseModel):
    kind: str
    title: str
    terms: Dict[str, Any]
    parties: List[Any]
    required_signers: List[str]
    participation_mode: str | None = None
    invited_parties: List[str] | None = None
    trigger_policy: Dict[str, Any] | None = None


class ContractBatchCreateRequest(BaseModel):
    actor_id: str
    contracts: list[ContractBatchItem]


class ContractBatchCreateResponseItem(BaseModel):
    index: int
    contract_id: str


class ContractBatchCreateResponse(BaseModel):
    contracts: list[ContractBatchCreateResponseItem]


@router.post("/contracts/batch_create")
async def contract_batch_create(req: ContractBatchCreateRequest) -> ContractBatchCreateResponse:
    assert_player_can_act(req.actor_id)
    try:
        contract_dicts = [
            {
                "kind": c.kind,
                "title": c.title,
                "terms": c.terms,
                "parties": _normalize_contract_party_ids(c.parties),
                "required_signers": c.required_signers,
                "participation_mode": c.participation_mode,
                "invited_parties": c.invited_parties,
                "trigger_policy": c.trigger_policy,
            }
            for c in req.contracts
        ]
        ids = _get_room_contract_service().create_contracts_batch(
            actor_id=req.actor_id,
            contracts=contract_dicts,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    items: list[ContractBatchCreateResponseItem] = [
        ContractBatchCreateResponseItem(index=idx, contract_id=cid)
        for idx, cid in enumerate(ids)
    ]
    return ContractBatchCreateResponse(contracts=items)


class ContractResponse(BaseModel):
    contract_id: str
    kind: str
    title: str
    terms: Dict[str, Any]
    status: str
    parties: List[str]
    required_signers: List[str]
    signatures: Dict[str, str]  # signer -> signed_at
    participation_mode: str
    invited_parties: List[str]
    creator_id: str | None = None
    trigger_policy: Dict[str, Any]
    created_at: str
    updated_at: str
    activated_at: str | None = None


@router.get("/contracts/{contract_id}")
async def contract_get(contract_id: str) -> ContractResponse:
    try:
        from ifrontier.infra.sqlite import contracts as contracts_db

        record = contracts_db.get_contract_as_dict(contract_id)
        
        if not record:
            raise HTTPException(status_code=404, detail="contract not found")
        
        terms = json.loads(record["terms_json"] or "{}")
        sigs_raw = json.loads(record["signed_parties_json"] or "[]")
        sigs_dict = {s: "SIGNED" for s in sigs_raw}

        return ContractResponse(
            contract_id=record["contract_id"],
            kind=record["kind"],
            title=record["title"],
            terms=terms,
            status=record["status"],
            parties=json.loads(record["parties_json"] or "[]"),
            required_signers=json.loads(record["required_signers_json"] or "[]"),
            signatures=sigs_dict,
            participation_mode=record["participation_mode"] or "ALL_SIGNERS",
            invited_parties=json.loads(record["invited_parties_json"] or "[]"),
            creator_id=str(record.get("creator_id") or "") or None,
            trigger_policy=json.loads(record.get("trigger_policy_json") or "{}"),
            created_at=record["created_at"],
            updated_at=record["updated_at"],
            activated_at=record.get("activated_at"),
        )
    except Exception as exc:
        if isinstance(exc, HTTPException):
            raise exc
        raise HTTPException(status_code=500, detail=str(exc))


class ContractJoinRequest(BaseModel):
    joiner: str


@router.post("/contracts/{contract_id}/join")
async def contract_join(contract_id: str, req: ContractJoinRequest) -> None:
    assert_player_can_act(req.joiner)
    try:
        _get_room_contract_service().join_contract(contract_id=contract_id, joiner=req.joiner)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class ContractSignRequest(BaseModel):
    signer: str


class ContractSignResponse(BaseModel):
    status: str


@router.post("/contracts/{contract_id}/sign")
async def contract_sign(contract_id: str, req: ContractSignRequest) -> ContractSignResponse:
    assert_player_can_act(req.signer)
    try:
        status = _get_room_contract_service().sign_contract(contract_id=contract_id, signer=str(req.signer).strip().lower())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ContractSignResponse(status=status.value)


class ContractActivateRequest(BaseModel):
    actor_id: str


@router.post("/contracts/{contract_id}/activate")
async def contract_activate(contract_id: str, req: ContractActivateRequest) -> None:
    assert_player_can_act(req.actor_id)
    try:
        _get_room_contract_service().activate_contract(contract_id=contract_id, actor_id=req.actor_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class ContractProposalCreateRequest(BaseModel):
    proposer: str
    proposal_type: str
    details: Dict[str, Any] = {}


class ContractProposalCreateResponse(BaseModel):
    proposal_id: str


@router.post("/contracts/{contract_id}/proposals/create")
async def contract_proposal_create(
    contract_id: str, req: ContractProposalCreateRequest
) -> ContractProposalCreateResponse:
    assert_player_can_act(req.proposer)
    try:
        proposal_id = _get_room_contract_service().create_proposal(
            contract_id=contract_id,
            proposal_type=req.proposal_type,
            proposer=req.proposer,
            details=req.details,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return ContractProposalCreateResponse(proposal_id=proposal_id)


class ContractProposalApproveRequest(BaseModel):
    approver: str


class ContractProposalApproveResponse(BaseModel):
    applied: bool
    contract_status: str
    proposal_type: str


@router.post("/contracts/{contract_id}/proposals/{proposal_id}/approve")
async def contract_proposal_approve(
    contract_id: str, proposal_id: str, req: ContractProposalApproveRequest
) -> ContractProposalApproveResponse:
    assert_player_can_act(req.approver)
    try:
        result = _get_room_contract_service().approve_proposal(
            contract_id=contract_id,
            proposal_id=proposal_id,
            approver=req.approver,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return ContractProposalApproveResponse(
        applied=bool(result.get("applied")),
        contract_status=str(result.get("contract_status")),
        proposal_type=str(result.get("proposal_type")),
    )


class ContractSettleRequest(BaseModel):
    actor_id: str


@router.post("/contracts/{contract_id}/settle")
async def contract_settle(contract_id: str, req: ContractSettleRequest) -> None:
    try:
        _get_room_contract_service().settle_contract(contract_id=contract_id, actor_id=req.actor_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class ContractRunRulesRequest(BaseModel):
    actor_id: str


@router.post("/contracts/{contract_id}/run_rules")
async def contract_run_rules(contract_id: str, req: ContractRunRulesRequest) -> None:
    try:
        _get_room_contract_service().run_rules(contract_id=contract_id, actor_id=req.actor_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class SocialFollowRequest(BaseModel):
    follower_id: str
    followee_id: str


@router.post("/social/follow")
async def social_follow(req: SocialFollowRequest) -> None:
    try:
        _get_room_news_service().follow(follower_id=req.follower_id, followee_id=req.followee_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# 全局编剧数据库初始化标志
_global_news_db_initialized = False

# 全局编剧数据库（用于存放剧本模板）
def _get_global_news_db_conn():
    import sqlite3
    import os
    db_path = os.getenv("IF_GLOBAL_STUDIO_DB", "global_studio.db")
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    
    global _global_news_db_initialized
    if not _global_news_db_initialized:
        from ifrontier.infra.sqlite.news import init_news_schema
        init_news_schema(conn)
        _seed_default_scenario_if_empty(conn)
        _global_news_db_initialized = True
        
    return conn


def _seed_default_scenario_if_empty(conn: sqlite3.Connection) -> None:
    existing = conn.execute(
        "SELECT COUNT(*) AS cnt FROM (SELECT scenario_id FROM news WHERE scenario_id IS NOT NULL UNION SELECT scenario_id FROM news_scenario_meta WHERE scenario_id IS NOT NULL)"
    ).fetchone()
    if existing and existing["cnt"] > 0:
        return

    from ifrontier.app.news_studio_defaults import get_default_scenario_template
    from ifrontier.services.world_template import import_scenario_package

    raw = get_default_scenario_template()
    # The default template now carries relative schedules, prewritten variants
    # and v2 metadata; it must go through the importer so schedules, local-id
    # mappings and metadata are persisted, not through the old main-card-only
    # INSERT.
    import_scenario_package(raw["scenario_id"], raw, actor_id="system", conn=conn)


class NewsScenarioWorldviewConfig(BaseModel):
    featured_symbols: List[str] = Field(default_factory=list)
    market_open_note: str = ""
    market_close_note: str = ""
    holiday_note: str = ""
    overview_note: str = ""


def _parse_scenario_worldview(raw: Any) -> NewsScenarioWorldviewConfig:
    if isinstance(raw, dict):
        try:
            return NewsScenarioWorldviewConfig(**raw)
        except Exception:
            pass
    return NewsScenarioWorldviewConfig()


def _parse_scenario_store_items(raw: Any) -> List[RoomNewsStoreItemConfig]:
    if not isinstance(raw, list):
        return []
    items: List[RoomNewsStoreItemConfig] = []
    for entry in raw:
        try:
            if isinstance(entry, RoomNewsStoreItemConfig):
                items.append(entry)
            elif isinstance(entry, dict):
                items.append(RoomNewsStoreItemConfig(**entry))
        except Exception:
            continue
    return items


@router.get("/global/studio/news/scenarios")
async def global_studio_news_scenarios() -> List[Dict[str, Any]]:
    conn = _get_global_news_db_conn()
    rows = conn.execute(
        """
        SELECT s.scenario_id,
               COALESCE(m.background_story, '') AS background_story
        FROM (
            SELECT scenario_id FROM news WHERE scenario_id IS NOT NULL
            UNION
            SELECT scenario_id FROM news_scenario_meta WHERE scenario_id IS NOT NULL
        ) s
        LEFT JOIN news_scenario_meta m ON m.scenario_id = s.scenario_id
        ORDER BY s.scenario_id
        """
    ).fetchall()
    results = []
    for r in rows:
        sid = r["scenario_id"]
        story = r["background_story"] or ""
        name = story.split("\n")[0].strip()[:60] if story else sid
        if name == sid:
            name = sid.replace("_", " ").title()
        results.append({"id": sid, "name": name})
    return results


@router.delete("/global/studio/news/scenarios/{scenario_id}")
async def global_studio_news_delete_scenario(scenario_id: str) -> Dict[str, Any]:
    """删除整个场景：包括所有卡片、元数据、排期/映射/模板关联。"""
    from ifrontier.services.world_template import delete_scenario

    return delete_scenario(scenario_id)


@router.get("/global/studio/news/scenarios/{scenario_id}/cards")
async def global_studio_news_scenario_cards(scenario_id: str) -> List[Dict[str, Any]]:
    # 彻底开放，不再校验身份
    conn = _get_global_news_db_conn()
    rows = conn.execute("SELECT * FROM news WHERE scenario_id = ? AND variant_id IS NULL", (scenario_id,)).fetchall()
    from ifrontier.infra.sqlite.news import NewsRecord
    return [NewsRecord.from_row(r).__dict__ for r in rows]


class NewsScenarioMetaRequest(BaseModel):
    actor_id: str
    background_story: str = ""
    worldview: NewsScenarioWorldviewConfig = Field(default_factory=NewsScenarioWorldviewConfig)
    news_store_items: List[RoomNewsStoreItemConfig] = Field(default_factory=list)
    correlation_id: UUID | None = None


class NewsScenarioMetaResponse(BaseModel):
    scenario_id: str
    background_story: str = ""
    worldview: NewsScenarioWorldviewConfig = Field(default_factory=NewsScenarioWorldviewConfig)
    news_store_items: List[RoomNewsStoreItemConfig] = Field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None


@router.get("/global/studio/news/scenarios/{scenario_id}/meta")
async def global_studio_news_scenario_meta(scenario_id: str) -> NewsScenarioMetaResponse:
    conn = _get_global_news_db_conn()
    row = conn.execute(
        "SELECT * FROM news_scenario_meta WHERE scenario_id = ? LIMIT 1",
        (scenario_id,),
    ).fetchone()
    if row is None:
        return NewsScenarioMetaResponse(scenario_id=scenario_id)

    worldview_raw = row["worldview_json"] if "worldview_json" in row.keys() else None
    store_items_raw = row["news_store_items_json"] if "news_store_items_json" in row.keys() else None
    return NewsScenarioMetaResponse(
        scenario_id=scenario_id,
        background_story=str(row["background_story"] or ""),
        worldview=_parse_scenario_worldview(json.loads(worldview_raw) if worldview_raw else {}),
        news_store_items=_parse_scenario_store_items(json.loads(store_items_raw) if store_items_raw else []),
        created_at=row["created_at"] or None,
        updated_at=row["updated_at"] or None,
    )


@router.patch("/global/studio/news/scenarios/{scenario_id}/meta")
async def global_studio_news_update_scenario_meta(scenario_id: str, req: NewsScenarioMetaRequest) -> NewsScenarioMetaResponse:
    _assert_studio_authorized(req.actor_id)
    now = datetime.now(timezone.utc).isoformat()
    conn = _get_global_news_db_conn()
    world_json = json.dumps(req.worldview.model_dump(), ensure_ascii=False)
    store_json = json.dumps([item.model_dump() for item in req.news_store_items], ensure_ascii=False)
    existing = conn.execute(
        "SELECT created_at FROM news_scenario_meta WHERE scenario_id = ? LIMIT 1",
        (scenario_id,),
    ).fetchone()
    created_at = existing["created_at"] if existing is not None else now
    with conn:
        conn.execute(
            """
            INSERT INTO news_scenario_meta (
                scenario_id, background_story, worldview_json, news_store_items_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(scenario_id) DO UPDATE SET
                background_story=excluded.background_story,
                worldview_json=excluded.worldview_json,
                news_store_items_json=excluded.news_store_items_json,
                updated_at=excluded.updated_at
            """,
            (scenario_id, req.background_story, world_json, store_json, created_at, now),
        )
    return await global_studio_news_scenario_meta(scenario_id)


class NewsScenarioPackage(BaseModel):
    scenario_id: str
    background_story: str = ""
    worldview: NewsScenarioWorldviewConfig = Field(default_factory=NewsScenarioWorldviewConfig)
    news_store_items: List[RoomNewsStoreItemConfig] = Field(default_factory=list)
    cards: List[Dict[str, Any]] = Field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None


class NewsScenarioPackageImportRequest(BaseModel):
    actor_id: str
    # Keep the v2 package intact: metadata/extensions, prewritten variants,
    # store/chain extensions and relative schedules must not be truncated by
    # the legacy Pydantic shape.
    package: Dict[str, Any]
    on_conflict: str = "replace"
    correlation_id: UUID | None = None


@router.get("/global/studio/news/templates/default")
async def global_studio_news_default_template() -> Dict[str, Any]:
    """返回默认世界模板（世界观、剧情树、新闻商店），可直接导入到新 scenario。"""
    return get_default_scenario_template()


@router.get("/global/studio/news/scenarios/{scenario_id}/package")
async def global_studio_news_export_package(scenario_id: str) -> Dict[str, Any]:
    """导出世界包：包含 v2 meta、预写变体、排期、映射与扩展元数据。"""
    from ifrontier.services.world_template import export_scenario_package

    return export_scenario_package(scenario_id)


@router.post("/global/studio/news/scenarios/{scenario_id}/package")
async def global_studio_news_import_package(
    scenario_id: str, req: NewsScenarioPackageImportRequest
) -> Dict[str, Any]:
    """导入世界包：校验后原子重建，局部 ID 整体映射；支持 replace/skip/error。"""
    from ifrontier.services.world_template import get_scenario_meta, import_scenario_package
    from ifrontier.services.world_template_common import (
        WorldPackageError,
        WorldScenarioConflictError,
    )

    _assert_studio_authorized(req.actor_id)
    try:
        result = import_scenario_package(
            scenario_id,
            req.package,
            actor_id=req.actor_id,
            on_conflict=str(req.on_conflict or "replace").lower(),
        )
    except WorldPackageError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "world_package_invalid", "message": str(exc), "report": exc.report},
        ) from exc
    except WorldScenarioConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "conflict", "message": str(exc), "report": exc.report},
        ) from exc
    meta = get_scenario_meta(scenario_id)
    meta["import_report"] = result
    return meta


class NewsCreateCardResponse(BaseModel):
    card_id: str
    event_id: UUID
    correlation_id: UUID | None


class NewsCreateCardRequest(BaseModel):
    actor_id: str
    kind: str
    card_id: str | None = None
    image_anchor_id: str | None = None
    image_uri: str | None = None
    text: str | None = None
    truth_payload: Dict[str, Any] | None = None
    symbols: list[str] = []
    tags: list[str] = []
    rarity: str = "COMMON"
    faction: str | None = None
    correlation_id: UUID | None = None
    # 新增扩展字段
    parent_card_id: str | None = None
    activation_prob: float = 1.0
    scheduled_at: str | None = None
    success_criteria: Dict[str, Any] | None = None
    failure_outcome: Dict[str, Any] | None = None
    scenario_id: str | None = None


class NewsUpdateCardRequest(BaseModel):
    actor_id: str
    kind: str | None = None
    image_anchor_id: str | None = None
    image_uri: str | None = None
    truth_payload: Dict[str, Any] | None = None
    symbols: list[str] | None = None
    tags: list[str] | None = None
    rarity: str | None = None
    faction: str | None = None
    parent_card_id: str | None = None
    activation_prob: float | None = None
    scheduled_at: str | None = None
    success_criteria: Dict[str, Any] | None = None
    failure_outcome: Dict[str, Any] | None = None
    scenario_id: str | None = None
    correlation_id: UUID | None = None


class NewsUpdateCardResponse(BaseModel):
    card_id: str
    event_id: UUID | None = None
    correlation_id: UUID | None = None


class NewsActivateCardRequest(BaseModel):
    actor_id: str
    text: str | None = None
    correlation_id: UUID | None = None


class NewsActivateCardResponse(BaseModel):
    card_id: str
    variant_id: str | None = None
    delivery_id: str | None = None
    event_id: UUID | None = None
    correlation_id: UUID | None = None


@router.post("/global/studio/news/cards")
async def global_studio_news_create_card(req: NewsCreateCardRequest) -> NewsCreateCardResponse:
    # 彻底开放，不再校验身份
    card_id = req.card_id or str(uuid4())
    conn = _get_global_news_db_conn()
    
    try:
        # 使用一个简化的逻辑直接存入全局库，不经过 NewsService 触发事件（因为此时没有房间环境）
        with conn:
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """
                INSERT OR REPLACE INTO news (
                    card_id, variant_id, kind, text, symbols_json, tags_json, 
                    publisher_id, published_at, is_suppressed, suppression_reason,
                    truth_payload_json, image_uri, image_anchor_id, preset_id, rarity, faction, created_at,
                    author_id, parent_variant_id, mutation_depth, influence_cost, risk_roll_json,
                    parent_card_id, activation_prob, scheduled_at, success_criteria_json, failure_outcome_json,
                    scenario_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    card_id, None, req.kind, req.text, json.dumps(req.symbols), json.dumps(req.tags),
                    req.actor_id, None, 0, None, json.dumps(req.truth_payload or {}),
                    req.image_uri, req.image_anchor_id, None,
                    (req.rarity or "COMMON").upper(), req.faction, now,
                    req.actor_id, None, 0, 0.0, json.dumps({}),
                    req.parent_card_id, req.activation_prob, req.scheduled_at,
                    json.dumps(req.success_criteria or {}), json.dumps(req.failure_outcome or {}),
                    req.scenario_id
                )
            )
        
        return NewsCreateCardResponse(
            card_id=card_id,
            event_id=uuid4(), # 占位，局外设计不产生真实事件
            correlation_id=req.correlation_id or uuid4(),
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")


@router.patch("/studio/news/cards/{card_id}")
async def studio_news_update_card(card_id: str, req: NewsUpdateCardRequest) -> NewsUpdateCardResponse:
    _assert_studio_authorized(req.actor_id)
    card = get_main_card(card_id)
    if card is None:
        raise HTTPException(status_code=404, detail="card not found")
    if card.variant_id is not None:
        raise HTTPException(status_code=400, detail="only main cards can be updated")
    if has_variant(card_id):
        raise HTTPException(status_code=400, detail="card already has variants and cannot be edited safely")

    updated_kind = str(req.kind or card.kind)
    updated_truth = dict(card.truth_payload or {})
    if req.truth_payload:
        updated_truth = dict(req.truth_payload)

    updated_symbols = list(req.symbols if req.symbols is not None else card.symbols or [])
    updated_tags = list(req.tags if req.tags is not None else card.tags or [])
    updated_rarity = str(req.rarity or card.rarity or "COMMON").upper()
    updated_faction = req.faction if req.faction is not None else card.faction

    save_news(
        card_id=card.card_id,
        kind=updated_kind,
        publisher_id=card.publisher_id,
        text=card.text,
        symbols=updated_symbols,
        tags=updated_tags,
        truth_payload=updated_truth,
        image_uri=req.image_uri if req.image_uri is not None else card.image_uri,
        image_anchor_id=req.image_anchor_id if req.image_anchor_id is not None else card.image_anchor_id,
        preset_id=card.preset_id,
        rarity=updated_rarity,
        author_id=card.author_id,
        parent_variant_id=card.parent_variant_id,
        mutation_depth=0,
        influence_cost=0.0,
        risk_roll=None,
        faction=updated_faction,
        parent_card_id=req.parent_card_id if req.parent_card_id is not None else card.parent_card_id,
        activation_prob=float(req.activation_prob if req.activation_prob is not None else card.activation_prob),
        scheduled_at=req.scheduled_at if req.scheduled_at is not None else card.scheduled_at,
        success_criteria=req.success_criteria if req.success_criteria is not None else card.success_criteria,
        failure_outcome=req.failure_outcome if req.failure_outcome is not None else card.failure_outcome,
        scenario_id=req.scenario_id if req.scenario_id is not None else card.scenario_id,
        activated_at=card.activated_at,
    )

    return NewsUpdateCardResponse(card_id=card.card_id, correlation_id=req.correlation_id)


@router.post("/news/cards/{card_id}/activate")
async def news_activate_card(card_id: str, req: NewsActivateCardRequest) -> NewsActivateCardResponse:
    assert_player_can_act(req.actor_id)
    from ifrontier.infra.sqlite.news_market import (
        ensure_news_market_schema,
        list_instances_by_card,
    )

    ensure_news_market_schema()
    if list_instances_by_card(card_id):
        # A market holding is activated through the inventory boundary so the
        # server-authored text and its single-use intervention credential are
        # issued atomically.  Client text is never accepted as content here.
        from ifrontier.app.market_inventory_api import activate_card_holding
        from ifrontier.services.news_market_common import MarketError

        try:
            result = activate_card_holding(card_id, req.actor_id, text=None)
        except MarketError as exc:
            raise HTTPException(status_code=int(exc.status_code), detail=exc.detail()) from exc
        return NewsActivateCardResponse(
            card_id=str(result.get("card_id") or card_id),
            variant_id=result.get("variant_id"),
            delivery_id=result.get("delivery_id"),
            event_id=result.get("event_id"),
            correlation_id=result.get("correlation_id") or req.correlation_id,
        )

    card = get_main_card(card_id)
    if card is None:
        raise HTTPException(status_code=404, detail="card not found")
    if card.variant_id is not None:
        raise HTTPException(status_code=400, detail="only main cards can be activated")
    if has_variant(card_id):
        raise HTTPException(status_code=400, detail="card already activated")

    bp_pool = prototype_registry.find_by_kind(str(card.kind))
    bp = bp_pool[0] if bp_pool else None
    trigger_mode = getattr(bp, "store_trigger_mode", StoreTriggerMode.IMMEDIATE) if bp else StoreTriggerMode.IMMEDIATE
    if not isinstance(trigger_mode, StoreTriggerMode):
        trigger_mode = StoreTriggerMode(str(trigger_mode))
    if trigger_mode == StoreTriggerMode.AUTO_CHAIN:
        raise HTTPException(status_code=400, detail="auto-chain cards activate through purchase")

    owner_id = get_card_owner(card_id)
    privileged_actor = req.actor_id == "system" or req.actor_id == "author" or str(req.actor_id).startswith("gm:")
    if owner_id is not None and owner_id != req.actor_id and not privileged_actor:
        raise HTTPException(status_code=403, detail="only the owner can activate this card")
    if owner_id is None and not privileged_actor:
        raise HTTPException(status_code=403, detail="card has no owner")

    # Legacy activation issues the card's server-authored content only.  Client
    # ``text`` is ignored (the market/inventory branch already refuses content
    # overrides) and the issuance goes through the authorised emit helper so
    # ``_can_issue_on_card`` applies; a player cannot inject a free variant.
    text = card.text or _get_room_news_service().get_preset_template(
        kind=card.kind, symbols=card.symbols
    )
    try:
        outcome = emit_variant_authorized(
            _get_room_news_service(),
            card_id=card.card_id,
            author_id=req.actor_id,
            text=text,
            parent_variant_id=None,
            correlation_id=req.correlation_id,
        )
    except NewsMutationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    variant_event = outcome.pop("event_json")
    variant_id = outcome["variant_id"]
    await hub.broadcast_many(["events", str(EventType.NEWS_VARIANT_EMITTED)], variant_event.model_dump())

    delivery_target = owner_id or req.actor_id
    delivery_id, delivered_event = _get_room_news_service().deliver_variant(
        variant_id=variant_id,
        to_player_id=str(delivery_target),
        from_actor_id=req.actor_id,
        visibility_level="NORMAL",
        delivery_reason="MANUAL_ACTIVATION",
        correlation_id=req.correlation_id,
    )
    if delivered_event is not None:
        await hub.broadcast_many(["events", str(EventType.NEWS_DELIVERED)], delivered_event.model_dump())

    return NewsActivateCardResponse(
        card_id=card.card_id,
        variant_id=variant_id,
        delivery_id=delivery_id,
        event_id=variant_event.event_id,
        correlation_id=variant_event.correlation_id,
    )



@router.get("/global/studio/news/cards/{card_id}/variants")
async def global_studio_news_variants(card_id: str) -> List[Dict[str, Any]]:
    conn = _get_global_news_db_conn()
    rows = conn.execute("SELECT * FROM news WHERE card_id = ? AND variant_id IS NOT NULL ORDER BY created_at ASC", (card_id,)).fetchall()
    from ifrontier.infra.sqlite.news import NewsRecord
    return [NewsRecord.from_row(r).__dict__ for r in rows]


class GlobalNewsEmitVariantRequest(BaseModel):
    card_id: str
    author_id: str
    text: str
    parent_variant_id: str | None = None

@router.post("/global/studio/news/variants/emit")
async def global_studio_news_emit_variant(req: GlobalNewsEmitVariantRequest):
    from uuid import uuid4
    from datetime import datetime, timezone
    import json
    
    conn = _get_global_news_db_conn()
    variant_id = str(uuid4())
    now = datetime.now(timezone.utc).isoformat()
    
    with conn:
        card = conn.execute("SELECT * FROM news WHERE card_id = ? AND variant_id IS NULL", (req.card_id,)).fetchone()
        if not card:
            raise HTTPException(status_code=404, detail="card not found in global db")
            
        conn.execute(
            """
            INSERT INTO news (
                card_id, variant_id, kind, text, symbols_json, tags_json, 
                published_at, is_suppressed, truth_payload_json, created_at,
                author_id, parent_variant_id, mutation_depth, influence_cost, risk_roll_json,
                scenario_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                req.card_id, variant_id, card["kind"], req.text, card["symbols_json"], card["tags_json"],
                now, 0, card["truth_payload_json"], now,
                req.author_id, req.parent_variant_id, 0, 0.0, json.dumps({}),
                card["scenario_id"]
            )
        )
    return {"variant_id": variant_id}


def _assert_studio_authorized(actor_id: str):
    is_privileged = actor_id == "author" or actor_id == "system" or str(actor_id).startswith("gm:")
    if not is_privileged:
        raise HTTPException(status_code=403, detail="studio access restricted")


@router.get("/studio/news/cards")
async def studio_news_cards(actor_id: str, limit: int = 100) -> List[Dict[str, Any]]:
    _assert_studio_authorized(actor_id)
    return _get_room_news_service().list_cards(limit=limit)


@router.get("/studio/news/cards/{card_id}/variants")
async def studio_news_variants(card_id: str, actor_id: str, limit: int = 100) -> List[Dict[str, Any]]:
    _assert_studio_authorized(actor_id)
    return _get_room_news_service().list_variants(card_id=card_id, limit=limit)


@router.get("/studio/news/presets")
async def studio_news_presets(actor_id: str) -> Dict[str, List[str]]:
    _assert_studio_authorized(actor_id)
    return _get_room_news_service().get_all_presets()


@router.get("/studio/news/scenarios")
async def studio_news_scenarios(actor_id: str) -> List[Dict[str, Any]]:
    _assert_studio_authorized(actor_id)
    # 简单实现：从 news 表中聚合唯一的 scenario_id
    from ifrontier.infra.sqlite.db import get_connection
    conn = get_connection()
    rows = conn.execute("SELECT DISTINCT scenario_id FROM news WHERE scenario_id IS NOT NULL").fetchall()
    return [{"id": r["scenario_id"], "name": r["scenario_id"]} for r in rows]


@router.get("/studio/news/scenarios/{scenario_id}/cards")
async def studio_news_scenario_cards(scenario_id: str, actor_id: str) -> List[Dict[str, Any]]:
    _assert_studio_authorized(actor_id)
    from ifrontier.infra.sqlite.db import get_connection
    conn = get_connection()
    rows = conn.execute("SELECT * FROM news WHERE scenario_id = ? AND variant_id IS NULL", (scenario_id,)).fetchall()
    from ifrontier.infra.sqlite.news import NewsRecord
    return [NewsRecord.from_row(r).__dict__ for r in rows]






@router.post("/news/cards")
async def news_create_card(req: NewsCreateCardRequest) -> NewsCreateCardResponse:
    # 该端点用于 GM、脚本或调试场景直接铸造卡牌。
    # 正式玩法中，玩家应通过 /news/store/purchase 获得卡牌，而不是自行创建。
    assert_player_can_act(req.actor_id)
    allow_direct_create = str(os.getenv("IF_NEWS_ALLOW_DIRECT_CREATE") or "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "y",
        "on",
    }
    is_privileged_actor = req.actor_id == "system" or str(req.actor_id).startswith("gm:")
    if not allow_direct_create and not is_privileged_actor:
        # 特别允许 author 身份，即使开关关闭
        if req.actor_id != "author":
            raise HTTPException(status_code=403, detail="direct news card creation restricted")

    try:
        card_id, event_json = _get_room_news_service().create_card(
            kind=req.kind,
            image_anchor_id=req.image_anchor_id,
            image_uri=req.image_uri,
            truth_payload=req.truth_payload,
            symbols=req.symbols,
            tags=req.tags,
            actor_id=req.actor_id,
            correlation_id=req.correlation_id,
            parent_card_id=req.parent_card_id,
            activation_prob=req.activation_prob,
            scheduled_at=req.scheduled_at,
            success_criteria=req.success_criteria,
            failure_outcome=req.failure_outcome,
            scenario_id=req.scenario_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await hub.broadcast_many(["events", str(EventType.NEWS_CARD_CREATED)], event_json.model_dump())

    return NewsCreateCardResponse(
        card_id=card_id,
        event_id=event_json.event_id,
        correlation_id=event_json.correlation_id,
    )


class NewsEmitVariantRequest(BaseModel):
    card_id: str
    author_id: str
    text: str
    parent_variant_id: str | None = None
    influence_cost: float = 0.0
    risk_roll: Dict[str, Any] | None = None
    visible_claim: Dict[str, Any] | None = None
    correlation_id: UUID | None = None
    request_id: str | None = None


class NewsEmitVariantResponse(BaseModel):
    variant_id: str
    event_id: UUID
    correlation_id: UUID | None
    billed: bool | None = None
    cost_cash: float | None = None
    depth: int | None = None
    edit_units: int | None = None
    is_rewritten: bool | None = None


@router.post("/news/variants/emit")
async def news_emit_variant(req: NewsEmitVariantRequest, request: Request = None) -> NewsEmitVariantResponse:
    endpoint = "POST /news/variants/emit"
    payload = req.model_dump(mode="json")
    replayed = _idempotent_early_replay(request, endpoint=endpoint, actor=req.author_id, payload=payload)
    if replayed is not None:
        return replayed
    replayed = _assert_can_act_with_replay(
        request, endpoint=endpoint, actor=req.author_id, payload=payload, player_id=req.author_id
    )
    if replayed is not None:
        return replayed
    guard = _idempotent_begin(request, endpoint=endpoint, actor=req.author_id, payload=payload)
    try:
        replayed = _replay_if_completed(guard)
        if replayed is not None:
            return replayed
        try:
            with transaction():
                # Parent-linked emit is a rewrite: it must go through the same
                # billed/permissioned mutation service (no free rewrite bypass).
                outcome = emit_variant_authorized(
                    _get_room_news_service(),
                    card_id=req.card_id,
                    author_id=req.author_id,
                    text=req.text,
                    parent_variant_id=req.parent_variant_id,
                    visible_claim=req.visible_claim,
                    risk_roll=req.risk_roll,
                    correlation_id=req.correlation_id,
                )
                event_json = outcome.pop("event_json")
                response = NewsEmitVariantResponse(
                    variant_id=outcome["variant_id"],
                    event_id=event_json.event_id,
                    correlation_id=event_json.correlation_id,
                    billed=bool(outcome.get("billed")),
                    cost_cash=float(outcome.get("cost_cash") or 0.0),
                    depth=int(outcome.get("depth") or 0),
                    edit_units=int(outcome.get("edit_units") or 0),
                    is_rewritten=bool(outcome.get("depth")),
                )
                guard.finalize(response)
        except idem.IdempotencyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except NewsMutationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        await hub.broadcast_many(["events", str(event_json.event_type)], event_json.model_dump())
        return response
    finally:
        guard.close()


class NewsMutateVariantRequest(BaseModel):
    parent_variant_id: str
    editor_id: str
    new_text: str
    influence_cost: float = 0.0
    spend_cash: float | None = None
    risk_roll: Dict[str, Any] | None = None
    visible_claim: Dict[str, Any] | None = None
    correlation_id: UUID | None = None
    request_id: str | None = None


class NewsMutateVariantResponse(BaseModel):
    new_variant_id: str
    event_id: UUID
    correlation_id: UUID | None
    edit_units: int | None = None
    cost_cash: float | None = None
    depth: int | None = None
    is_rewritten: bool | None = None
    visible_claim: Optional[Dict[str, Any]] = None


@router.post("/news/variants/mutate")
async def news_mutate_variant(req: NewsMutateVariantRequest, request: Request = None) -> NewsMutateVariantResponse:
    endpoint = "POST /news/variants/mutate"
    payload = req.model_dump(mode="json")
    replayed = _idempotent_early_replay(request, endpoint=endpoint, actor=req.editor_id, payload=payload)
    if replayed is not None:
        return replayed
    replayed = _assert_can_act_with_replay(
        request, endpoint=endpoint, actor=req.editor_id, payload=payload, player_id=req.editor_id
    )
    if replayed is not None:
        return replayed
    guard = _idempotent_begin(request, endpoint=endpoint, actor=req.editor_id, payload=payload)
    try:
        replayed = _replay_if_completed(guard)
        if replayed is not None:
            return replayed
        try:
            with transaction():
                # Server-side visible-diff pricing + cumulative billing + parent
                # read permission + atomic charge/version/progress.  `spend_cash`
                # is only a maximum acceptable budget, never the charged amount.
                outcome = mutate_variant_charged(
                    _get_room_news_service(),
                    parent_variant_id=req.parent_variant_id,
                    editor_id=req.editor_id,
                    new_text=req.new_text,
                    max_spend_cash=req.spend_cash,
                    visible_claim=req.visible_claim,
                    risk_roll=req.risk_roll,
                    correlation_id=req.correlation_id,
                )
                response = NewsMutateVariantResponse(
                    new_variant_id=outcome.new_variant_id,
                    event_id=outcome.event_id,
                    correlation_id=outcome.correlation_id,
                    edit_units=outcome.edit_units,
                    cost_cash=outcome.cost_cash,
                    depth=outcome.depth,
                    is_rewritten=True,
                    visible_claim=outcome.visible_claim,
                )
                guard.finalize(response)
        except idem.IdempotencyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except NewsMutationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        await hub.broadcast_many(["events", str(EventType.NEWS_VARIANT_MUTATED)], outcome.event_json.model_dump())
        return response
    finally:
        guard.close()


class NewsPropagateRequest(BaseModel):
    variant_id: str
    from_actor_id: str
    visibility_level: str = "NORMAL"
    spend_influence: float = 0.0
    spend_cash: float | None = None
    limit: int = 50
    correlation_id: UUID | None = None
    request_id: str | None = None


class NewsPropagateResponse(BaseModel):
    delivered: int
    correlation_id: UUID | None


class NewsPropagateQuoteRequest(BaseModel):
    variant_id: str
    from_actor_id: str
    spend_cash: float
    limit: int = 50


class NewsPropagateQuoteResponse(BaseModel):
    mutation_depth: int
    per_delivery_cost: float
    requested_limit: int
    affordable_limit: int
    estimated_total_cost: float


class NewsBroadcastRequest(BaseModel):
    variant_id: str
    actor_id: str
    channel: str
    visibility_level: str = "NORMAL"
    limit_users: int = 5000
    correlation_id: UUID | None = None
    request_id: str | None = None


class NewsBroadcastResponse(BaseModel):
    delivered: int
    event_id: UUID
    correlation_id: UUID | None


@router.post("/news/propagate/quote")
async def news_propagate_quote(
    req: NewsPropagateQuoteRequest, request: Request = None
) -> NewsPropagateQuoteResponse:
    requested_limit = int(req.limit)
    if requested_limit <= 0:
        raise HTTPException(status_code=400, detail="limit must be > 0")

    budget = float(req.spend_cash)
    if budget <= 0:
        raise HTTPException(status_code=400, detail="spend_cash must be > 0")

    # A quote reveals the version's rewrite depth, so the requester must be
    # able to read that exact version (same non-leaking answer as mutate/emit).
    variant_row = _authorize_propagate_sender(req.variant_id, req.from_actor_id)
    depth = int(variant_row.get("mutation_depth") or 0)

    base_unit = float(os.getenv("IF_NEWS_PROPAGATE_CASH_PER_DELIVERY") or "500.0")
    mutation_mult = float(os.getenv("IF_NEWS_PROPAGATE_MUTATION_MULT") or "1.0")
    per_delivery_cost = base_unit * (1.0 + (float(depth) * mutation_mult))

    affordable = int(budget // per_delivery_cost)
    if affordable < 0:
        affordable = 0

    affordable_limit = min(requested_limit, affordable)
    if affordable_limit < 0:
        affordable_limit = 0

    estimated_total_cost = float(per_delivery_cost) * float(affordable_limit)
    return NewsPropagateQuoteResponse(
        mutation_depth=int(depth),
        per_delivery_cost=float(per_delivery_cost),
        requested_limit=int(requested_limit),
        affordable_limit=int(affordable_limit),
        estimated_total_cost=float(estimated_total_cost),
    )


async def _converge_legacy_promotion_replay(
    req: NewsPropagateRequest,
    request: Request | None,
    payload: Dict[str, Any],
) -> None:
    """Converge once-only bot reactions for a cached/replayed keyed promotion."""
    key = _idempotency_key(request, payload)
    if not key:
        return
    from ifrontier.services import news_delivery_legacy as legacy_delivery

    try:
        await asyncio.to_thread(
            legacy_delivery.converge_promotion_reactions,
            actor=req.from_actor_id,
            request_key=key,
            correlation_id=req.correlation_id,
            reactor=legacy_delivery.legacy_reactor(_commonbot_emergency_runner),
        )
    except Exception:
        _log.exception("Legacy promotion replay reaction convergence failed")


async def _converge_legacy_broadcast_replay(replayed: Any) -> None:
    """Converge once-only bot reactions for a cached/replayed broadcast."""
    from ifrontier.services import news_delivery_legacy as legacy_delivery

    try:
        await asyncio.to_thread(
            legacy_delivery.converge_broadcast_reaction,
            replayed,
            reactor=legacy_delivery.legacy_reactor(_get_room_commonbot_emergency_runner()),
        )
    except Exception:
        _log.exception("Legacy broadcast replay reaction convergence failed")


def _propagate_core(
    req: NewsPropagateRequest,
    *,
    request_key: str | None = None,
    commit_hook: Any = None,
) -> tuple[NewsPropagateResponse, list[EventEnvelopeJson]]:
    """Delegate the legacy promotion body to the shared delivery bridge.

    Actor authorization (the HTTP route pre-check keeps 403/404 semantics),
    recipient selection, per-delivery pricing, real-ledger charging only for
    actually written deliveries, unified deliveries/receipts and the
    observational ``legacy:promote:*`` plan/step all live in
    ``services.news_delivery_legacy.paid_promote_variant``.  ``commit_hook`` is
    invoked inside that transaction so the HTTP idempotency result commits
    atomically with the charge and delivery rows; once-only bot reactions run
    after commit.  WebSocket fan-out stays in the endpoint.
    """
    from ifrontier.services import news_delivery_legacy as legacy_delivery

    outcome = legacy_delivery.paid_promote_variant(
        _get_room_news_service(),
        variant_id=req.variant_id,
        from_actor_id=req.from_actor_id,
        limit=int(req.limit),
        spend_cash=req.spend_cash,
        visibility_level=req.visibility_level,
        request_key=request_key,
        correlation_id=req.correlation_id,
        reactor=legacy_delivery.legacy_reactor(_commonbot_emergency_runner),
        commit_hook=commit_hook,
    )
    response = NewsPropagateResponse(
        delivered=int(outcome.get("delivered") or 0),
        correlation_id=outcome.get("correlation_id"),
    )
    return response, list(outcome.get("events") or [])


@router.post("/news/propagate")
async def news_propagate(req: NewsPropagateRequest, request: Request = None) -> NewsPropagateResponse:
    endpoint = "POST /news/propagate"
    payload = req.model_dump(mode="json")
    replayed = _idempotent_early_replay(request, endpoint=endpoint, actor=req.from_actor_id, payload=payload)
    if replayed is not None:
        await _converge_legacy_promotion_replay(req, request, payload)
        return replayed
    replayed = _assert_can_act_with_replay(
        request, endpoint=endpoint, actor=req.from_actor_id, payload=payload, player_id=req.from_actor_id
    )
    if replayed is not None:
        await _converge_legacy_promotion_replay(req, request, payload)
        return replayed
    guard = _idempotent_begin(request, endpoint=endpoint, actor=req.from_actor_id, payload=payload)
    try:
        replayed = _replay_if_completed(guard)
        if replayed is not None:
            await _converge_legacy_promotion_replay(req, request, payload)
            return replayed
        request_key = _idempotency_key(request, payload)
        try:
            # The sender must be able to read the exact version they forward.
            # The route-level predicate keeps the legacy HTTP status (403/404)
            # and the service re-checks before any delivery or charge.
            if int(req.limit) > 0:
                _authorize_propagate_sender(req.variant_id, req.from_actor_id)

            def _finalize_propagate(outcome: Dict[str, Any]) -> None:
                guard.finalize(
                    NewsPropagateResponse(
                        delivered=int(outcome.get("delivered") or 0),
                        correlation_id=outcome.get("correlation_id"),
                    )
                )

            response, delivered_events = _propagate_core(
                req, request_key=request_key, commit_hook=_finalize_propagate
            )
        except idem.IdempotencyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        for ev in delivered_events:
            await hub.broadcast_many(["events", str(EventType.NEWS_DELIVERED)], ev.model_dump())
        return response
    finally:
        guard.close()


@router.post("/news/broadcast")
async def news_broadcast(req: NewsBroadcastRequest, request: Request = None) -> NewsBroadcastResponse:
    """List a variant for lookup. Only authenticated operators may request inbox delivery."""
    from ifrontier.services.auth import admin_authorized

    # Never infer push authority from actor/channel, even in no-auth rooms.
    # Separate replay scopes prevent a cached operator response or legacy
    # reaction recovery from crossing into a player request.
    push = admin_authorized(dict(request.headers) if request is not None else {})
    endpoint = "POST /news/broadcast" if push else "POST /news/broadcast#listing"
    payload = req.model_dump(mode="json")
    replayed = _idempotent_early_replay(request, endpoint=endpoint, actor=req.actor_id, payload=payload)
    if replayed is not None:
        if push:
            await _converge_legacy_broadcast_replay(replayed)
        return replayed
    replayed = _assert_can_act_with_replay(
        request, endpoint=endpoint, actor=req.actor_id, payload=payload, player_id=req.actor_id
    )
    if replayed is not None:
        if push:
            await _converge_legacy_broadcast_replay(replayed)
        return replayed
    guard = _idempotent_begin(request, endpoint=endpoint, actor=req.actor_id, payload=payload)
    try:
        replayed = _replay_if_completed(guard)
        if replayed is not None:
            if push:
                await _converge_legacy_broadcast_replay(replayed)
            return replayed
        if not push:
            try:
                with transaction():
                    _authorize_public_broadcast(req.variant_id, req.actor_id)
                    listing = _get_room_news_service().list_public_variant(
                        variant_id=req.variant_id, actor_id=req.actor_id, correlation_id=req.correlation_id
                    )
                    response = NewsBroadcastResponse(
                        delivered=0, event_id=listing.event_id, correlation_id=listing.correlation_id
                    )
                    guard.finalize(response)
                return response
            except idem.IdempotencyError as exc:
                raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        service_replayed = False
        from ifrontier.infra.sqlite import news_delivery as nd_db
        from ifrontier.services import news_delivery_legacy as legacy_delivery

        nd_db.ensure_schema()
        try:
            with transaction():
                # A private recipient may forward privately, but only the
                # version author / root owner-publisher (or a trusted operator)
                # may turn a version into a global broadcast.
                _authorize_public_broadcast(req.variant_id, req.actor_id)
                delivered, ev, service_replayed = _broadcast_variant_with_replay(
                    _get_room_news_service(),
                    variant_id=req.variant_id,
                    channel=req.channel,
                    visibility_level=req.visibility_level,
                    actor_id=req.actor_id,
                    limit_users=int(req.limit_users),
                    correlation_id=req.correlation_id,
                )
                # Observational legacy plan/step + timings: distinguishable by
                # its ``legacy:`` plan id, NULL owner_card_id and synthetic
                # target, so tick advancement / authored suppression and
                # observer views never treat it as a scenario step.
                legacy_delivery.record_legacy_broadcast(
                    plan_id=legacy_delivery.legacy_broadcast_plan_id(ev.correlation_id),
                    variant_id=req.variant_id,
                    event=ev,
                    delivered_count=int(delivered),
                    requested_channel=req.channel,
                    visibility_level=req.visibility_level,
                    actor_id=req.actor_id,
                    replayed=bool(service_replayed),
                )
                response = NewsBroadcastResponse(
                    delivered=delivered,
                    event_id=ev.event_id,
                    correlation_id=ev.correlation_id,
                )
                guard.finalize(response)
        except idem.IdempotencyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # A correlation-id replay (another key, or a legacy no-key retry) is
        # already fully persisted: do not re-publish it over WS.  Bot reactions
        # still go through the shared once-only marker/correlation gate so a
        # crash between commit and reaction converges on retry, while an
        # already-reacted correlation (or a fresh exposure) keeps its existing
        # semantics.
        if not service_replayed:
            await hub.broadcast_many(["events", str(EventType.NEWS_BROADCASTED)], ev.model_dump())
        legacy_delivery.run_broadcast_reaction(
            plan_id=legacy_delivery.legacy_broadcast_plan_id(ev.correlation_id),
            event=ev,
            reactor=legacy_delivery.legacy_reactor(_get_room_commonbot_emergency_runner()),
        )
        return response
    finally:
        guard.close()


class NewsSuppressRequest(BaseModel):
    actor_id: str
    chain_id: str
    spend_influence: float
    signal_class: str | None = None
    scope: str = "chain"
    correlation_id: UUID | None = None
    request_id: str | None = None


class NewsSuppressResponse(BaseModel):
    event_id: UUID
    correlation_id: UUID | None


@router.post("/news/suppress")
async def news_suppress(req: NewsSuppressRequest, request: Request = None) -> NewsSuppressResponse:
    _require_news_operator(request, req.actor_id)
    endpoint = "POST /news/suppress"
    payload = req.model_dump(mode="json")
    replayed = _idempotent_early_replay(request, endpoint=endpoint, actor=req.actor_id, payload=payload)
    if replayed is not None:
        return replayed
    replayed = _assert_can_act_with_replay(
        request, endpoint=endpoint, actor=req.actor_id, payload=payload, player_id=req.actor_id
    )
    if replayed is not None:
        return replayed
    guard = _idempotent_begin(request, endpoint=endpoint, actor=req.actor_id, payload=payload)
    try:
        replayed = _replay_if_completed(guard)
        if replayed is not None:
            return replayed
        try:
            with transaction():
                event_json = _news_tick_engine.suppress_propagation(
                    actor_id=req.actor_id,
                    chain_id=req.chain_id,
                    spend_influence=req.spend_influence,
                    correlation_id=req.correlation_id,
                )
                response = NewsSuppressResponse(
                    event_id=event_json.event_id, correlation_id=event_json.correlation_id
                )
                guard.finalize(response)
        except idem.IdempotencyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        await hub.broadcast_many(["events", str(EventType.NEWS_PROPAGATION_SUPPRESSED)], event_json.model_dump())
        return response
    finally:
        guard.close()


class NewsOwnershipGrantRequest(BaseModel):
    card_id: str
    to_user_id: str
    granter_id: str
    correlation_id: UUID | None = None
    request_id: str | None = None


class NewsOwnershipTransferRequest(BaseModel):
    card_id: str
    from_user_id: str
    to_user_id: str
    transferred_by: str
    correlation_id: UUID | None = None
    request_id: str | None = None


class NewsOwnershipEventResponse(BaseModel):
    event_id: UUID
    correlation_id: UUID | None


class NewsOwnedCardsResponse(BaseModel):
    cards: list[str]


class NewsChainStartRequest(BaseModel):
    kind: str
    actor_id: str
    t0_seconds: int
    t0_at: str | None = None
    omen_interval_seconds: int
    abort_probability: float
    grant_count: int
    seed: int
    symbols: list[str] = []
    correlation_id: UUID | None = None
    extra_truth: Dict[str, Any] | None = None


class NewsChainStartResponse(BaseModel):
    chain_id: str
    major_card_id: str
    correlation_id: UUID | None = None
    t0_at: str


class NewsTickRequest(BaseModel):
    now_iso: str | None = None
    limit: int = 50


class NewsTickResponse(BaseModel):
    now: str
    chains: List[Dict[str, Any]]
    spawned_events: List[Dict[str, Any]]


@router.post("/news/chains/start")
async def news_chain_start(req: NewsChainStartRequest, request: Request = None) -> NewsChainStartResponse:
    _require_news_operator(request, req.actor_id)
    t0_at: datetime | None = None
    if req.t0_at:
        try:
            t0_at = datetime.fromisoformat(str(req.t0_at))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid t0_at") from exc

    try:
        result = _news_tick_engine.start_chain(
            kind=req.kind,
            actor_id=req.actor_id,
            t0_seconds=int(req.t0_seconds),
            t0_at=t0_at,
            omen_interval_seconds=int(req.omen_interval_seconds),
            abort_probability=float(req.abort_probability),
            grant_count=int(req.grant_count),
            seed=int(req.seed),
            symbols=list(req.symbols or []),
            correlation_id=req.correlation_id,
            extra_truth=req.extra_truth,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    card_event = result.get("card_created_event")
    chain_event = result.get("chain_started_event")
    if card_event is not None:
        await hub.broadcast_many(["events", str(EventType.NEWS_CARD_CREATED)], card_event.model_dump())
    if chain_event is not None:
        await hub.broadcast_many(["events", str(EventType.NEWS_CHAIN_STARTED)], chain_event.model_dump())

    return NewsChainStartResponse(
        chain_id=str(result["chain_id"]),
        major_card_id=str(result["major_card_id"]),
        correlation_id=req.correlation_id,
        t0_at=result["t0_at"].isoformat() if hasattr(result["t0_at"], "isoformat") else str(result["t0_at"]),
    )


@router.post("/news/tick")
async def news_tick(req: NewsTickRequest, request: Request = None) -> NewsTickResponse:
    _require_news_operator(request)
    now: datetime | None = None
    if req.now_iso:
        try:
            now = datetime.fromisoformat(str(req.now_iso))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid now_iso") from exc
    result = await _news_tick_engine.tick(now=now, limit=int(req.limit))
    return NewsTickResponse(
        now=str(result["now"]),
        chains=list(result.get("chains") or []),
        spawned_events=list(result.get("spawned_events") or []),
    )


@router.post("/news/ownership/grant")
async def news_ownership_grant(req: NewsOwnershipGrantRequest, request: Request = None) -> NewsOwnershipEventResponse:
    endpoint = "POST /news/ownership/grant"
    payload = req.model_dump(mode="json")
    replayed = _idempotent_early_replay(request, endpoint=endpoint, actor=req.granter_id, payload=payload)
    if replayed is not None:
        return replayed
    replayed = _assert_can_act_with_replay(
        request, endpoint=endpoint, actor=req.granter_id, payload=payload, player_id=req.granter_id
    )
    if replayed is not None:
        return replayed
    guard = _idempotent_begin(request, endpoint=endpoint, actor=req.granter_id, payload=payload)
    try:
        replayed = _replay_if_completed(guard)
        if replayed is not None:
            return replayed
        try:
            with transaction():
                # Only the current card owner/publisher may grant ownership; a
                # market-backed holding is single-owner and must move through
                # the inventory transfer boundary instead.
                _authorize_legacy_grant(req.card_id, req.granter_id)
                event_json = _get_room_news_service().grant_ownership(
                    card_id=req.card_id,
                    to_user_id=req.to_user_id,
                    granter_id=req.granter_id,
                    correlation_id=req.correlation_id,
                )
                response = NewsOwnershipEventResponse(
                    event_id=event_json.event_id, correlation_id=event_json.correlation_id
                )
                guard.finalize(response)
        except idem.IdempotencyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        await hub.broadcast_many(["events", str(EventType.NEWS_OWNERSHIP_GRANTED)], event_json.model_dump())
        return response
    finally:
        guard.close()


@router.post("/news/ownership/transfer")
async def news_ownership_transfer(req: NewsOwnershipTransferRequest, request: Request = None) -> NewsOwnershipEventResponse:
    from ifrontier.infra.sqlite.news_market import (
        ensure_news_market_schema,
        list_instances_by_card,
    )

    ensure_news_market_schema()
    if list_instances_by_card(req.card_id):
        # Market holdings carry a single-owner card, inventory row and (for
        # intervention holdings) a credential.  They must move together, so a
        # market card never goes through the legacy ownership-only transfer.
        from ifrontier.app.market_inventory_api import transfer_card_holding
        from ifrontier.services.news_market_common import MarketError

        endpoint = "POST /news/ownership/transfer"
        payload = req.model_dump(mode="json")
        replayed = _idempotent_early_replay(
            request, endpoint=endpoint, actor=req.from_user_id, payload=payload
        )
        if replayed is not None:
            return replayed
        replayed = _assert_can_act_with_replay(
            request,
            endpoint=endpoint,
            actor=req.from_user_id,
            payload=payload,
            player_id=req.from_user_id,
        )
        if replayed is not None:
            return replayed
        guard = _idempotent_begin(
            request, endpoint=endpoint, actor=req.from_user_id, payload=payload
        )
        try:
            replayed = _replay_if_completed(guard)
            if replayed is not None:
                return replayed
            try:
                with transaction():
                    result = transfer_card_holding(
                        req.card_id,
                        req.from_user_id,
                        req.to_user_id,
                        price_cash=0.0,
                    )
                    response = NewsOwnershipEventResponse(
                        event_id=result.get("event_id"),
                        correlation_id=result.get("correlation_id") or req.correlation_id,
                    )
                    guard.finalize(response)
            except MarketError as exc:
                raise HTTPException(
                    status_code=int(exc.status_code), detail=exc.detail()
                ) from exc
            except idem.IdempotencyError as exc:
                raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            await hub.broadcast_many(
                ["events", str(EventType.NEWS_OWNERSHIP_TRANSFERRED)],
                {
                    "event_type": str(EventType.NEWS_OWNERSHIP_TRANSFERRED),
                    "card_id": req.card_id,
                    "from_user_id": req.from_user_id,
                    "to_user_id": req.to_user_id,
                    "event_id": str(response.event_id),
                },
            )
            return response
        finally:
            guard.close()

    endpoint = "POST /news/ownership/transfer"
    payload = req.model_dump(mode="json")
    replayed = _idempotent_early_replay(request, endpoint=endpoint, actor=req.from_user_id, payload=payload)
    if replayed is not None:
        return replayed
    replayed = _assert_can_act_with_replay(
        request, endpoint=endpoint, actor=req.from_user_id, payload=payload, player_id=req.from_user_id
    )
    if replayed is not None:
        return replayed
    guard = _idempotent_begin(request, endpoint=endpoint, actor=req.from_user_id, payload=payload)
    try:
        replayed = _replay_if_completed(guard)
        if replayed is not None:
            return replayed
        try:
            with transaction():
                event_json = _get_room_news_service().transfer_ownership(
                    card_id=req.card_id,
                    from_user_id=req.from_user_id,
                    to_user_id=req.to_user_id,
                    transferred_by=req.transferred_by,
                    correlation_id=req.correlation_id,
                )
                response = NewsOwnershipEventResponse(
                    event_id=event_json.event_id, correlation_id=event_json.correlation_id
                )
                guard.finalize(response)
        except idem.IdempotencyError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        await hub.broadcast_many(["events", str(EventType.NEWS_OWNERSHIP_TRANSFERRED)], event_json.model_dump())
        return response
    finally:
        guard.close()


@router.get("/news/ownership/{user_id}")
async def news_ownership_list(user_id: str, limit: int = 200) -> NewsOwnedCardsResponse:
    cards = _get_room_news_service().list_owned_cards(user_id=user_id, limit=limit)
    return NewsOwnedCardsResponse(cards=cards)


class NewsStorePurchaseRequest(BaseModel):
    buyer_user_id: str
    kind: str = ""
    # 鍙€夛細娴嬭瘯/鐗规畩鍦烘櫙涓嬪厑璁歌嚜瀹氫箟浠锋牸锛涗笉鎻愪緵鍒欎娇鐢ㄧ郴缁熶环
    price_cash: float | None = None
    max_price_cash: float | None = None
    offer_id: str | None = None
    expected_price_cash: float | None = None
    expected_price_version: int | None = None
    accept_auto_chain: bool = False
    preset_id: str | None = None
    image_anchor_id: str | None = None
    image_uri: str | None = None
    truth_payload: Dict[str, Any] | None = None
    symbols: list[str] = []
    tags: list[str] = []
    initial_text: str = ""

    # Only used for MAJOR_EVENT
    t0_seconds: int = 60
    t0_at: str | None = None
    omen_interval_seconds: int = 10
    abort_probability: float = 0.3
    grant_count: int = 2
    seed: int = 1
    correlation_id: UUID | None = None
    request_id: str | None = None


class NewsStorePurchaseResponse(BaseModel):
    kind: str
    buyer_user_id: str
    card_id: str | None = None
    variant_id: str | None = None
    chain_id: str | None = None


def _topo_sort_chain_tree(nodes: list[NewsStoreChainTreeNode]) -> list[NewsStoreChainTreeNode]:
    """对链树节点按 parent_node_id 做拓扑排序，根节点在前。"""
    node_by_id = {n.node_id: n for n in nodes}
    visited: set[str] = set()
    ordered: list[NewsStoreChainTreeNode] = []

    def _visit(node: NewsStoreChainTreeNode) -> None:
        if node.node_id in visited:
            return
        visited.add(node.node_id)
        parent_id = node.parent_node_id
        if parent_id and parent_id in node_by_id:
            _visit(node_by_id[parent_id])
        ordered.append(node)

    for n in nodes:
        _visit(n)
    return ordered


def _expand_store_chain_tree(
    *,
    chain_tree: list[NewsStoreChainTreeNode],
    root_card_id: str,
    buyer_user_id: str,
    purchase_event_id: str,
    base_time: datetime,
    req_symbols: list[str],
    active_item: RoomNewsStoreItemConfig | None,
    correlation_id: UUID | None,
) -> list[tuple[str, EventEnvelopeJson]]:
    """把商品链树展开成一组 scheduled news 卡片，返回 (card_id, card_created_event) 列表。"""
    if not chain_tree:
        return []

    ordered = _topo_sort_chain_tree(chain_tree)
    # 建立 parent_node_id -> generated card_id 映射
    node_id_to_card_id: dict[str, str] = {}
    created_events: list[tuple[str, EventEnvelopeJson]] = []
    cumulative_delay: dict[str, int] = {}

    for node in ordered:
        parent_node_id = node.parent_node_id
        if parent_node_id and parent_node_id in node_id_to_card_id:
            parent_card_id = node_id_to_card_id[parent_node_id]
            cumulative_delay[node.node_id] = cumulative_delay.get(parent_node_id, 0) + (node.scheduled_delay_seconds or 0)
        else:
            parent_card_id = root_card_id
            cumulative_delay[node.node_id] = node.scheduled_delay_seconds or 0

        node_symbols = list(node.symbols or req_symbols or [])
        node_tags = list(node.tags or active_item.tags if active_item else [])
        node_tags.append("store_chain")
        node_truth = dict(node.truth_payload or {})
        node_truth.update({
            "purchase_event_id": purchase_event_id,
            "chain_node_id": node.node_id,
            "parent_chain_node_id": parent_node_id,
        })

        scheduled_at = (base_time + timedelta(seconds=cumulative_delay[node.node_id])).isoformat()
        card_id, card_event = _get_room_news_service().create_card(
            kind=str(node.kind).upper(),
            image_anchor_id=None,
            image_uri=None,
            truth_payload=node_truth,
            symbols=node_symbols,
            tags=node_tags,
            actor_id=buyer_user_id,
            rarity="COMMON",
            correlation_id=correlation_id,
            parent_card_id=parent_card_id,
            activation_prob=float(node.activation_prob or 1.0),
            scheduled_at=scheduled_at,
        )
        node_id_to_card_id[node.node_id] = card_id
        created_events.append((card_id, card_event))

    return created_events


@router.post("/news/store/purchase")
async def news_store_purchase(req: NewsStorePurchaseRequest, request: Request = None) -> NewsStorePurchaseResponse:
    # Delegate the legacy endpoint to the server-quoted market boundary while
    # preserving the old response fields, idempotency scope and WS fan-out.
    from ifrontier.app.market_inventory_api import legacy_store_purchase_handler

    return await legacy_store_purchase_handler(req, request)

    from ifrontier.infra.sqlite.securities import list_securities

    endpoint = "POST /news/store/purchase"
    payload = req.model_dump(mode="json")
    replayed = _idempotent_early_replay(request, endpoint=endpoint, actor=req.buyer_user_id, payload=payload)
    if replayed is not None:
        return replayed
    replayed = _assert_can_act_with_replay(
        request, endpoint=endpoint, actor=req.buyer_user_id, payload=payload, player_id=req.buyer_user_id
    )
    if replayed is not None:
        return replayed

    kind_key = str(req.kind).upper()
    req_symbols = list(req.symbols or [])

    source, scenario_item, _scenario_id, legacy_item = _resolve_active_store_item(kind_key)
    active_item = scenario_item or legacy_item

    bp_pool = prototype_registry.find_by_kind(kind_key)
    bp = bp_pool[0] if bp_pool else None

    if source != "blueprint":
        if active_item is None:
            raise HTTPException(status_code=400, detail="unknown kind")
        requires_symbols = bool(active_item.requires_symbols)
        trigger_mode = StoreTriggerMode(str(active_item.trigger_mode or "IMMEDIATE").upper())
        system_price = float(active_item.price_cash or 0.0)
        if system_price <= 0:
            raise HTTPException(status_code=400, detail="invalid system price")
        if requires_symbols and not req_symbols:
            raise HTTPException(status_code=400, detail="symbols required for this kind")
        tags = list(active_item.tags or [])
        rarity = str(active_item.rarity or (str(getattr(bp.rarity, "value", bp.rarity)) if bp else "COMMON")).upper()
        chain_kind = str(active_item.chain_kind or kind_key).upper()
        chain_defaults = dict(active_item.chain_defaults or {})
        chain_tree = list(active_item.chain_tree or [])
    else:
        if bp is None:
            raise HTTPException(status_code=400, detail="unknown kind")

        requires_symbols = bool(bp.store_requires_symbols)
        trigger_mode = bp.resolve_store_trigger_mode()

        req_price = float(req.price_cash) if req.price_cash is not None else 0.0
        system_price = req_price if req_price > 0 else bp.resolve_store_price_cash()
        if system_price <= 0:
            raise HTTPException(status_code=400, detail="invalid system price")
        if requires_symbols and not req_symbols:
            raise HTTPException(status_code=400, detail="symbols required for this kind")

        tags = list(getattr(bp, "tags", []) or [])
        rarity = str(getattr(bp.rarity, "value", bp.rarity)).upper()
        chain_kind = bp.resolve_store_chain_kind()
        chain_defaults = bp.resolve_store_chain_defaults()
        chain_tree = []

    guard = _idempotent_begin(request, endpoint=endpoint, actor=req.buyer_user_id, payload=payload)
    replayed = _replay_if_completed(guard)
    if replayed is not None:
        guard.close()
        return replayed

    purchase_event_id = str(uuid4())
    broadcast_queue: list[tuple[EventType, EventEnvelopeJson]] = []

    try:
        with transaction():
            # 1) 先扣款；若后续失败，整个事务回滚，资金不会丢失。
            spend_cash(account_id=req.buyer_user_id, amount=float(system_price), event_id=purchase_event_id)

            if trigger_mode == StoreTriggerMode.AUTO_CHAIN:
                # 如果商家配置了链树，优先用链树展开；否则回退到旧版 start_chain。
                if chain_tree:
                    root_text = req.initial_text or (active_item.description if active_item is not None else "")
                    root_card_id, root_card_event = _get_room_news_service().create_card(
                        kind=kind_key,
                        image_anchor_id=req.image_anchor_id,
                        image_uri=req.image_uri,
                        truth_payload=dict(req.truth_payload or {}),
                        symbols=req_symbols,
                        tags=[*tags, "store_chain_root"],
                        actor_id=req.buyer_user_id,
                        rarity=rarity,
                        correlation_id=req.correlation_id,
                    )
                    broadcast_queue.append((EventType.NEWS_CARD_CREATED, root_card_event))

                    # emit 根卡，让子节点可以通过 has_variant 依赖它
                    root_variant_id, root_variant_event = _get_room_news_service().emit_variant(
                        card_id=root_card_id,
                        author_id=req.buyer_user_id,
                        text=root_text,
                        parent_variant_id=None,
                        influence_cost=0.0,
                        risk_roll=None,
                        correlation_id=req.correlation_id,
                    )
                    broadcast_queue.append((EventType.NEWS_VARIANT_EMITTED, root_variant_event))

                    # 重要事件全局广播
                    if kind_key in {"MAJOR_EVENT", "WORLD_EVENT", "EARNINGS", "DISCLOSURE"}:
                        broadcasted_count, broadcast_event, broadcast_replayed = _broadcast_variant_with_replay(
                            _get_room_news_service(),
                            variant_id=root_variant_id,
                            channel="GLOBAL_MANDATORY",
                            visibility_level="NORMAL",
                            actor_id=req.buyer_user_id,
                            limit_users=5000,
                            correlation_id=req.correlation_id,
                        )
                        if broadcast_event is not None and not broadcast_replayed:
                            broadcast_queue.append((EventType.NEWS_DELIVERED, broadcast_event))

                    try:
                        ownership_event = _get_room_news_service().grant_ownership(
                            card_id=root_card_id,
                            to_user_id=req.buyer_user_id,
                            granter_id="system",
                            correlation_id=req.correlation_id,
                        )
                        broadcast_queue.append((EventType.NEWS_OWNERSHIP_GRANTED, ownership_event))
                    except ValueError:
                        pass

                    base_time = economic_now()
                    chain_events = _expand_store_chain_tree(
                        chain_tree=chain_tree,
                        root_card_id=root_card_id,
                        buyer_user_id=req.buyer_user_id,
                        purchase_event_id=purchase_event_id,
                        base_time=base_time,
                        req_symbols=req_symbols,
                        active_item=active_item,
                        correlation_id=req.correlation_id,
                    )
                    for _cid, ev in chain_events:
                        broadcast_queue.append((EventType.NEWS_CARD_CREATED, ev))

                    response = NewsStorePurchaseResponse(
                        kind=str(req.kind),
                        buyer_user_id=str(req.buyer_user_id),
                        card_id=root_card_id,
                        variant_id=root_variant_id,
                        chain_id=None,
                    )
                else:
                    t0_at = None
                    if req.t0_at and str(req.t0_at).strip():
                        try:
                            t0_at = datetime.fromisoformat(str(req.t0_at).strip())
                        except ValueError:
                            t0_at = None

                    sec_symbols = [s.symbol for s in list_securities(status="TRADABLE")]
                    if not sec_symbols:
                        sec_symbols = ["BLUEGOLD", "MARS_GEN", "CIVILBANK", "NEURALINK"]

                    _log.info("Starting chain for %s -> %s, t0_at=%s, symbols=%s", req.kind, chain_kind, t0_at, req_symbols or sec_symbols)
                    result = _news_tick_engine.start_chain(
                        kind=chain_kind,
                        actor_id=req.buyer_user_id,
                        t0_seconds=int(chain_defaults.get("t0_seconds", req.t0_seconds)),
                        t0_at=t0_at,
                        omen_interval_seconds=int(chain_defaults.get("omen_interval_seconds", req.omen_interval_seconds)),
                        abort_probability=float(chain_defaults.get("abort_probability", req.abort_probability)),
                        grant_count=int(chain_defaults.get("grant_count", req.grant_count)),
                        seed=int(chain_defaults.get("seed", req.seed)),
                        symbols=req_symbols if req_symbols else sec_symbols,
                        correlation_id=req.correlation_id,
                    )

                    card_event = result.get("card_created_event")
                    chain_event = result.get("chain_started_event")
                    if card_event is not None:
                        broadcast_queue.append((EventType.NEWS_CARD_CREATED, card_event))
                    if chain_event is not None:
                        broadcast_queue.append((EventType.NEWS_CHAIN_STARTED, chain_event))

                    major_card_id = str(result["major_card_id"])
                    try:
                        ownership_event = _get_room_news_service().grant_ownership(
                            card_id=major_card_id,
                            to_user_id=req.buyer_user_id,
                            granter_id="system",
                            correlation_id=req.correlation_id,
                        )
                        broadcast_queue.append((EventType.NEWS_OWNERSHIP_GRANTED, ownership_event))
                    except ValueError:
                        pass

                    response = NewsStorePurchaseResponse(
                        kind=str(req.kind),
                        buyer_user_id=str(req.buyer_user_id),
                        chain_id=str(result["chain_id"]),
                        card_id=major_card_id,
                        variant_id=None,
                    )
            elif trigger_mode == StoreTriggerMode.MANUAL:
                card_id, card_event = _get_room_news_service().create_card(
                    kind=req.kind,
                    image_anchor_id=req.image_anchor_id,
                    image_uri=req.image_uri,
                    truth_payload=req.truth_payload,
                    symbols=req_symbols,
                    tags=tags if source != "blueprint" else req.tags,
                    actor_id=req.buyer_user_id,
                    rarity=rarity,
                    correlation_id=req.correlation_id,
                )
                broadcast_queue.append((EventType.NEWS_CARD_CREATED, card_event))

                try:
                    ownership_event = _get_room_news_service().grant_ownership(
                        card_id=card_id,
                        to_user_id=req.buyer_user_id,
                        granter_id="system",
                        correlation_id=req.correlation_id,
                    )
                    broadcast_queue.append((EventType.NEWS_OWNERSHIP_GRANTED, ownership_event))
                except ValueError:
                    pass

                response = NewsStorePurchaseResponse(
                    kind=str(req.kind),
                    buyer_user_id=str(req.buyer_user_id),
                    card_id=str(card_id),
                    variant_id=None,
                    chain_id=None,
                )
            else:
                # IMMEDIATE: 等效为“随机捡到”的新闻，先投递给购买者。
                initial_text = req.initial_text

                card_id, card_event = _get_room_news_service().create_card(
                    kind=req.kind,
                    image_anchor_id=req.image_anchor_id,
                    image_uri=req.image_uri,
                    truth_payload=req.truth_payload,
                    symbols=req_symbols,
                    tags=tags if source != "blueprint" else req.tags,
                    actor_id=req.buyer_user_id,
                    rarity=rarity,
                    correlation_id=req.correlation_id,
                )
                broadcast_queue.append((EventType.NEWS_CARD_CREATED, card_event))

                variant_id, variant_event = _get_room_news_service().emit_variant(
                    card_id=card_id,
                    author_id=req.buyer_user_id,
                    text=initial_text or (active_item.description if active_item is not None else ""),
                    parent_variant_id=None,
                    influence_cost=0.0,
                    risk_roll=None,
                    correlation_id=req.correlation_id,
                )
                broadcast_queue.append((EventType.NEWS_VARIANT_EMITTED, variant_event))

                try:
                    ownership_event = _get_room_news_service().grant_ownership(
                        card_id=card_id,
                        to_user_id=req.buyer_user_id,
                        granter_id="system",
                        correlation_id=req.correlation_id,
                    )
                    broadcast_queue.append((EventType.NEWS_OWNERSHIP_GRANTED, ownership_event))
                except ValueError:
                    pass

                _delivery_id, delivered_event = _get_room_news_service().deliver_variant(
                    variant_id=variant_id,
                    to_player_id=req.buyer_user_id,
                    from_actor_id="system",
                    visibility_level="NORMAL",
                    delivery_reason="PURCHASED",
                    correlation_id=req.correlation_id,
                )
                broadcast_queue.append((EventType.NEWS_DELIVERED, delivered_event))

                response = NewsStorePurchaseResponse(
                    kind=str(req.kind),
                    buyer_user_id=str(req.buyer_user_id),
                    card_id=str(card_id),
                    variant_id=str(variant_id),
                    chain_id=None,
                )
            guard.finalize(response)
        guard.mark_committed()
    except HTTPException:
        guard.close()
        raise
    except idem.IdempotencyError as exc:
        guard.close()
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except Exception as exc:
        guard.close()
        _log.warning("Purchase failed for %s: %s; rolled back", req.buyer_user_id, exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 事务提交成功后，再广播事件；失败则已回滚，不会广播。
    try:
        for event_type, event in broadcast_queue:
            await hub.broadcast_many(["events", str(event_type)], event.model_dump())
    finally:
        guard.close()

    return response
