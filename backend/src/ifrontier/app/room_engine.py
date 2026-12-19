from __future__ import annotations

import asyncio
import logging
from typing import Dict, List, Optional
from ifrontier.infra.sqlite.db import room_id_var
from ifrontier.infra.sqlite.schema import init_schema
from ifrontier.app.ws import hub
from ifrontier.app.room_meta import load_room_meta

from ifrontier.services.contract_agent import ContractAgent
from ifrontier.services.rule_scheduler import ContractRuleScheduler
from ifrontier.services.news_tick_scheduler import NewsTickScheduler
from ifrontier.services.market_session_scheduler import MarketSessionScheduler
from ifrontier.services.market_maker_scheduler import MarketMakerScheduler
from ifrontier.services.hosting_scheduler import HostingScheduler
from ifrontier.services.victory_scheduler import VictoryScheduler


_log = logging.getLogger(__name__)


class RoomEngine:
    def __init__(self, room_id: str):
        self.room_id = room_id
        
        self.contract_scheduler: Optional[ContractRuleScheduler] = None
        self.news_scheduler: Optional[NewsTickScheduler] = None
        self.market_session_scheduler: Optional[MarketSessionScheduler] = None
        self.market_maker_scheduler: Optional[MarketMakerScheduler] = None
        self.hosting_scheduler: Optional[HostingScheduler] = None
        self.victory_scheduler: Optional[VictoryScheduler] = None
        
        # 房间级服务实例
        self.news_service: Optional[Any] = None
        self.news_tick_engine: Optional[Any] = None
        self.event_store: Optional[Any] = None
        self.commonbot_emergency_runner: Optional[Any] = None
        self.chat_service: Optional[Any] = None
        self.contract_service: Optional[Any] = None
        # Real world-action hook for single-use intervention credentials.  It
        # executes the trusted `world_action` authored on the consumed holding's
        # offer inside the same transaction as the credential consumption.
        self.world_intervention_hook: Optional[Any] = None
        # Room-scoped information-economy services.  The attestation service
        # is shared by the production scheduler (single tick owner) and the
        # application query/command layer so they see the same persisted
        # decisions and adapters.  Defaults are created explicitly during
        # initialize_db, never lazily by read/query paths.
        self.attestation_service: Optional[Any] = None
        self.news_evidence_service: Optional[Any] = None
        self._schedulers_started = False

    def _make_broadcaster(self):
        room_id_captured = self.room_id
        async def _broadcast(ev: dict) -> None:
            chs = ["events"]
            ev_type = ev.get("event_type")
            if ev_type:
                chs.append(str(ev_type))
            await hub.broadcast_many(chs, ev, room_id=room_id_captured)
        return _broadcast

    def _get_room_channel_size(self):
        room_id_captured = self.room_id
        async def _size(channel: str) -> int:
            return await hub.get_channel_size(channel, room_id=room_id_captured)
        return _size

    def _make_world_intervention_hook(self):
        """Build the real world-action hook used by the formal consume path.

        The hook executes the trusted ``world_action`` authored on the consumed
        holding's offer inside the caller's atomic credential transaction.
        """
        from ifrontier.services.world_intervention import build_world_hook

        return build_world_hook(
            news_service=self.news_service, event_store=self.event_store
        )

    def initialize_db(self):
        """Initialize the schema and seed data for this room."""
        token = room_id_var.set(self.room_id)
        try:
            # 1. Initialize schema
            init_schema()

            # 1.0 Round 25 durable due-work queue (delayed reactions,
            # propagation, promotion batches).  Idempotent; write paths also
            # self-ensure so service-level callers and old rooms stay safe.
            from ifrontier.infra.sqlite.news_time import ensure_schema as _ensure_news_time_schema

            _ensure_news_time_schema()

            # 1.05 Round 25 cash promotion/suppression ledger tables.
            from ifrontier.infra.sqlite.news_economy import ensure_schema as _ensure_news_economy_schema

            _ensure_news_economy_schema()

            # 1.06 Round 25 viral propagation/first-receipt ledger tables.
            from ifrontier.infra.sqlite.news_flow import ensure_schema as _ensure_news_flow_schema

            _ensure_news_flow_schema()

            # 1.07 Round 25 unified delivery schema.  M3 promotion batches may be
            # the first news action in a fresh room; the batch handler runs in a
            # transaction where lazy DDL is forbidden, so prepare it at bootstrap
            # (idempotent; old rooms also get additive tables here).
            from ifrontier.infra.sqlite.news_delivery import ensure_schema as _ensure_news_delivery_schema

            _ensure_news_delivery_schema(force=True)

            # 1a. Ensure the additive world-fact / plot-instance tables exist
            # before any write transaction (idempotent; also covers rooms whose
            # schema predates the explicit init_schema migration) so consuming
            # an intervention credential never does DDL inside its transaction.
            from ifrontier.services.world_intervention import prepare_schema as _prepare_world_action_schema

            _prepare_world_action_schema()

            # 1b. Explicitly initialize the default certification agencies
            # (issuer + independent reviewer) at this room's economic instant.
            # This is the only place that lazily seeds them: read-only credit
            # and evidence queries must never create world state.  Repeated
            # room starts are idempotent and create no duplicate accounts,
            # events or money (all initial balances remain zero).
            from ifrontier.services.attestation_world import (
                ensure_room_attestation_world,
            )
            from ifrontier.services.game_time import economic_now

            ensure_room_attestation_world(now=economic_now())
            
            from ifrontier.app.api import _news_service

            # 2. Setup bots and seed news
            from ifrontier.infra.sqlite.bots import default_bot_profiles, init_bot_accounts
            init_bot_accounts()
            
            bots = default_bot_profiles()
            bot_ids = [b.account_id for b in bots] + ["system"]
            _news_service.ensure_bot_users(bot_ids)
            
            # 3. Import scenario if specified
            room_meta = load_room_meta(self.room_id)
            scenario_id = room_meta.game_settings.scenario_id if room_meta else None
            # Instantiate from the room's own frozen world-template snapshot.
            # The snapshot is captured once (at room creation / first boot),
            # adopted from legacy rows for an already-running room, or already
            # prepared explicitly via /world-studio.  initialize_db never reads
            # a hot-edited global template for a room that has a snapshot.
            from ifrontier.services.world_template_room import (
                initialize_room_world_template,
            )

            world_template_result = initialize_room_world_template(self.room_id)
            if world_template_result is not None:
                _log.info(
                    "Room '%s' world template: %s (template=%s version=%s cards=%s)",
                    self.room_id,
                    world_template_result.get("mode"),
                    (world_template_result.get("snapshot") or {}).get("template_id"),
                    (world_template_result.get("snapshot") or {}).get("template_version"),
                    len((world_template_result.get("snapshot") or {}).get("cards") or []),
                )
            elif scenario_id:
                # A bound scenario without a usable snapshot must not silently
                # read the mutable global authoring copy.  Keep the room
                # deterministic; an explicit reload can pin it later.
                _log.warning(
                    "Room '%s' has scenario '%s' but no world-template snapshot was available",
                    self.room_id,
                    scenario_id,
                )
            else:
                _news_service.init_news_seed_data()
        finally:
            room_id_var.reset(token)

    def _import_scenario_from_global_db(self, scenario_id: str):
        """将剧本从全局库拷贝到当前房间库"""
        from ifrontier.app.api import _get_global_news_db_conn
        from ifrontier.infra.sqlite.db import get_connection
        
        global_conn = _get_global_news_db_conn()
        room_conn = get_connection()
        
        rows = global_conn.execute("SELECT * FROM news WHERE scenario_id = ?", (scenario_id,)).fetchall()
        if not rows:
            return
            
        import json
        with room_conn:
            for r in rows:
                room_conn.execute(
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
                        r["card_id"], r["variant_id"], r["kind"], r["text"], r["symbols_json"], r["tags_json"],
                        r["publisher_id"], r["published_at"], r["is_suppressed"], r["suppression_reason"],
                        r["truth_payload_json"], r["image_uri"], r["image_anchor_id"], r["preset_id"], r["rarity"], r["faction"], r["created_at"],
                        r["author_id"], r["parent_variant_id"], r["mutation_depth"], r["influence_cost"], r["risk_roll_json"],
                        r["parent_card_id"], r["activation_prob"], r["scheduled_at"],
                        r["success_criteria_json"], r["failure_outcome_json"],
                        r["scenario_id"]
                    )
                )

    def start_schedulers(self):
        if self._schedulers_started or self.contract_scheduler is not None:
            return
        broadcaster = self._make_broadcaster()
        get_size = self._get_room_channel_size()

        room_meta = load_room_meta(self.room_id)
        game_settings = room_meta.game_settings.model_dump(exclude_none=True) if room_meta else {}
        if room_meta:
            game_settings.setdefault("game_started_at", room_meta.game_started_at or room_meta.created_at)

        from ifrontier.app.api import (
            _make_broadcaster_for_events,
        )
        from ifrontier.infra.sqlite.event_store import SqliteEventStore
        from ifrontier.services.news import NewsService
        from ifrontier.services.news_tick import NewsTickEngine
        from ifrontier.services.commonbot_emergency import CommonBotEmergencyRunner
        from ifrontier.services.chat import ChatService
        from ifrontier.services.contracts import ContractService
        from ifrontier.services.market_analytics import get_market_trends
        from ifrontier.services.attestation_services import AttestationService
        from ifrontier.services.news_evidence import NewsEvidenceService

        # 为每个房间创建独立的事件存储和服务实例，确保房间隔离
        room_event_store = SqliteEventStore()
        room_contract_service = ContractService(room_event_store)
        room_news_service = NewsService(room_event_store)
        room_chat_service = ChatService(event_store=room_event_store)
        room_news_tick_engine = NewsTickEngine(room_event_store, room_news_service, broadcaster=broadcaster)
        # The scheduler and application layer share one room-scoped
        # attestation service.  ensure_defaults=False: defaults were created
        # explicitly by initialize_db; a scheduler start must not silently
        # write world state if a room skipped initialization.
        room_attestation_service = AttestationService(
            event_store=room_event_store,
            ensure_defaults=False,
        )
        room_news_evidence_service = NewsEvidenceService(
            event_store=room_event_store,
            attestation=room_attestation_service,
        )
        room_commonbot_emergency_runner = CommonBotEmergencyRunner(
            news=room_news_service,
            event_store=room_event_store,
            market_data_provider=lambda symbols: get_market_trends(symbols=symbols),
            broadcaster=broadcaster,
        )

        # 房间级别的 make_user_facade，注入本房间的服务实例
        def _room_make_user_facade(user_id: str):
            from ifrontier.services.user_capabilities import UserCapabilityFacade
            return UserCapabilityFacade(
                user_id=user_id,
                contract_service=room_contract_service,
                contract_agent=ContractAgent(),
                chat_service=room_chat_service,
                news_service=room_news_service,
                event_store=room_event_store,
            )

        # 保存房间级服务实例，供 API 层访问
        self.contract_service = room_contract_service
        self.news_service = room_news_service
        self.chat_service = room_chat_service
        self.news_tick_engine = room_news_tick_engine
        self.commonbot_emergency_runner = room_commonbot_emergency_runner
        self.attestation_service = room_attestation_service
        self.news_evidence_service = room_news_evidence_service
        self.event_store = room_event_store
        # The formal consume path calls this hook inside the atomic credential
        # consumption boundary; it realises the offer's trusted world_action.
        self.world_intervention_hook = self._make_world_intervention_hook()

        ai_mode = bool(game_settings.get("ai_simulation_mode", False))
        news_interval = int(game_settings.get("small_news_interval_seconds", 60))
        chain_interval = int(game_settings.get("chain_interval_seconds", 600))

        self.contract_scheduler = ContractRuleScheduler(
            contract_service=room_contract_service,
            attestation_service=room_attestation_service,
            tick_interval_seconds=1.0,
            batch_size=50,
            max_concurrency=5,
            channel_for_online_stats="presence",
            get_channel_size=get_size,
            bypass_human_gate=ai_mode,
        )

        self.news_scheduler = NewsTickScheduler(
            tick_engine=room_news_tick_engine,
            tick_interval_seconds=1.0,
            batch_size=50,
            broadcaster=broadcaster,
            channel_for_online_stats="presence",
            get_channel_size=get_size,
            bypass_human_gate=ai_mode,
        )

        self.market_session_scheduler = MarketSessionScheduler(
            runner=room_commonbot_emergency_runner,
            tick_interval_seconds=1.0,
            broadcaster=broadcaster,
            channel_for_online_stats="presence",
            get_channel_size=get_size,
            bypass_human_gate=ai_mode,
        )

        self.market_maker_scheduler = MarketMakerScheduler(
            tick_interval_seconds=1.0,
            broadcaster=broadcaster,
            channel_for_online_stats="presence",
            get_channel_size=get_size,
            bypass_human_gate=ai_mode,
        )

        self.hosting_scheduler = HostingScheduler(
            min_players=8,
            tick_interval_seconds=1.0,
            max_per_tick=20 if ai_mode else 2,
            channel_for_online_stats="presence",
            get_channel_size=get_size,
            broadcaster=broadcaster,
            make_facade=_room_make_user_facade,
            bypass_human_gate=ai_mode,
        )

        self.victory_scheduler = VictoryScheduler(
            tick_interval_seconds=5.0,
            broadcaster=broadcaster,
            get_channel_size=get_size,
            room_settings=game_settings,
            news_service=room_news_service,
            bypass_human_gate=ai_mode,
        )

        # AI 模拟模式：加快新闻生成节奏
        if ai_mode:
            room_news_tick_engine._small_news_interval_seconds = news_interval
            room_news_tick_engine._chain_interval_seconds = chain_interval

        token = room_id_var.set(self.room_id)
        try:
            self.contract_scheduler.start()
            self.news_scheduler.start()
            self.market_session_scheduler.start()
            self.market_maker_scheduler.start()
            self.hosting_scheduler.start()
            self.victory_scheduler.start()
            self._schedulers_started = True
        finally:
            room_id_var.reset(token)

    async def stop_schedulers(self):
        if not self._schedulers_started and not any(
            scheduler is not None
            for scheduler in (
                self.contract_scheduler,
                self.news_scheduler,
                self.market_session_scheduler,
                self.market_maker_scheduler,
                self.hosting_scheduler,
                self.victory_scheduler,
            )
        ):
            # Still close any room connections for a partially started engine.
            self._close_room_connections()
            return
        tasks = []
        if self.victory_scheduler: tasks.append(self.victory_scheduler.stop())
        if self.hosting_scheduler: tasks.append(self.hosting_scheduler.stop())
        if self.market_maker_scheduler: tasks.append(self.market_maker_scheduler.stop())
        if self.market_session_scheduler: tasks.append(self.market_session_scheduler.stop())
        if self.news_scheduler: tasks.append(self.news_scheduler.stop())
        if self.contract_scheduler: tasks.append(self.contract_scheduler.stop())
        
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        self.contract_scheduler = None
        self.news_scheduler = None
        self.market_session_scheduler = None
        self.market_maker_scheduler = None
        self.hosting_scheduler = None
        self.victory_scheduler = None
        self.attestation_service = None
        self.news_evidence_service = None
        self.world_intervention_hook = None
        self._schedulers_started = False
            
        # 释放 SQLite 数据库连接，允许被外部（如 shutil.rmtree）删除
        self._close_room_connections()

    def _close_room_connections(self) -> None:
        """Close every thread's cached SQLite connection for this room.

        Schedulers run ticks in worker threads while HTTP handlers use the
        event-loop thread; closing only the current thread's connection left
        stale handles / stale data in reused worker threads after a room was
        stopped, deleted or reopened.
        """
        from ifrontier.infra.sqlite.db import close_connection
        try:
            from ifrontier.infra.sqlite.db import close_room_connections

            close_room_connections(self.room_id)
        except ImportError:
            close_connection(self.room_id)


class RoomManager:
    def __init__(self):
        self._rooms: Dict[str, RoomEngine] = {}
        self._lock = asyncio.Lock()

    async def start_room(self, room_id: str) -> None:
        async with self._lock:
            if room_id in self._rooms:
                return
            
            engine = RoomEngine(room_id)
            
            # 使用 await to_thread 来执行同步的 DB 初始化
            try:
                await asyncio.to_thread(engine.initialize_db)
                engine.start_schedulers()
            except Exception:
                # A failed startup must not leave partial schedulers or worker
                # thread connections behind for the next activation attempt.
                try:
                    await engine.stop_schedulers()
                except Exception:
                    pass
                raise
            
            self._rooms[room_id] = engine

    async def stop_room(self, room_id: str) -> None:
        async with self._lock:
            engine = self._rooms.pop(room_id, None)
            if engine:
                await engine.stop_schedulers()

    async def stop_all(self) -> None:
        async with self._lock:
            for engine in self._rooms.values():
                await engine.stop_schedulers()
            self._rooms.clear()

    def get_active_rooms(self) -> List[str]:
        return list(self._rooms.keys())

    def is_room_active(self, room_id: str) -> bool:
        return room_id in self._rooms

    def active_room_count(self) -> int:
        return len(self._rooms)
    
    def get_room_engine(self, room_id: str) -> Optional[RoomEngine]:
        """获取指定房间的引擎实例"""
        return self._rooms.get(room_id)

room_manager = RoomManager()
