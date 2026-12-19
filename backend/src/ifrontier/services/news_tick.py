from __future__ import annotations

import asyncio
import inspect
import json
import random as py_random
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional
from uuid import UUID, uuid4

from ifrontier.core.logger import get_logger
from ifrontier.domain.events.envelope import EventActor, EventEnvelope, EventEnvelopeJson

_log = get_logger(__name__)
from ifrontier.domain.events.payloads import (
    NewsChainStartedPayload,
    NewsPropagationSuppressedPayload,
    NewsVariantEmittedPayload,
)
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite import news_chain as news_chain_db
from ifrontier.infra.sqlite.db import transaction
from ifrontier.services.commonbot_emergency import CommonBotEmergencyRunner
from ifrontier.services.news import NewsService
from ifrontier.services.game_time import economic_now, parse_time_utc
from ifrontier.services import news_time
from ifrontier.services.news_tick_recovery import (
    CHAIN_BROADCAST_KINDS,
    # Re-exported for existing callers/tests of this module.
    CHAIN_FINALIZED_EVENT,
    CHAIN_NOTIFIED_EVENT,
    SCENARIO_SETTLED_EVENT,
    _find_omen_round_card,
    advance_engine_deliveries,
    append_chain_notified,
    append_scenario_settled,
    broadcast_scenario_success,
    chain_broadcast_correlation_id,
    chain_finalized_event_id,
    chain_notified_event_id,
    emit_scenario_failure,
    finalize_chain_round,
    prepare_delivery_plans,
    recover_chains,
    recover_scenario_cards,
    scenario_settled_event_id,
    try_exclusive_group_block,
)


def _accepts_now(fn: Any) -> bool:
    """Whether a news collaborator accepts the explicit economic-now snapshot.

    Production ``NewsService`` methods accept ``now``; lightweight test doubles
    without it keep working by falling back to their internal clock.
    """
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if "now" in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


@dataclass(frozen=True)
class ChainConfig:
    kind: str
    t0_seconds: int
    omen_interval_seconds: int
    abort_probability: float
    grant_count: int
    seed: int


class NewsTickEngine:
    def __init__(
        self,
        event_store: SqliteEventStore,
        news_service: NewsService,
        broadcaster: Callable[[Dict[str, Any]], Awaitable[None]] | None = None,
        *,
        small_news_interval_seconds: int = 60,
        chain_interval_seconds: int = 600,
    ) -> None:
        from ifrontier.services.market_analytics import get_market_trends
        self._event_store = event_store
        self._news = news_service
        self._broadcaster = broadcaster
        self._small_news_interval_seconds = int(small_news_interval_seconds)
        self._chain_interval_seconds = int(chain_interval_seconds)
        self._commonbot_emergency_runner = CommonBotEmergencyRunner(
            news=self._news,
            event_store=self._event_store,
            market_data_provider=get_market_trends,
            broadcaster=broadcaster,
        )
        self._tick_lock = asyncio.Lock()
        # 初始化为逻辑时钟的过去时刻，确保启动后立即触发首轮投放；
        # 暂停中的房间也以冻结的逻辑时刻为基准，不读取墙钟。
        past = economic_now() - timedelta(hours=1)
        self._last_small_news_at: datetime | None = past
        self._last_chain_at: datetime | None = past

    @staticmethod
    def _news_now_kwargs(method: Any, now: datetime) -> Dict[str, Any]:
        """Pass the tick snapshot to real NewsService methods, skip for old test doubles."""
        return {"now": now} if _accepts_now(method) else {}

    def suppress_propagation(
        self,
        *,
        actor_id: str,
        chain_id: str,
        spend_influence: float,
        signal_class: str | None = None,
        scope: str = "chain",
        correlation_id: UUID | None = None,
    ) -> EventEnvelopeJson:
        if spend_influence <= 0:
            raise ValueError("spend_influence must be > 0")

        now = economic_now()
        suppression_id = str(uuid4())
        sc = str(signal_class or "ANY")

        ok = news_chain_db.add_suppression_budget(chain_id=str(chain_id), spend=float(spend_influence))
        if not ok:
            raise ValueError("chain not found")

        payload = NewsPropagationSuppressedPayload(
            suppression_id=suppression_id,
            actor_id=str(actor_id),
            target_chain_id=str(chain_id),
            target_card_id=None,
            target_variant_id=None,
            spend_influence=float(spend_influence),
            scope=str(scope or "chain"),
            suppressed_at=now,
        )
        env = EventEnvelope[NewsPropagationSuppressedPayload](
            event_type=EventType.NEWS_PROPAGATION_SUPPRESSED,
            occurred_at=now,
            correlation_id=correlation_id or uuid4(),
            actor=EventActor(user_id=str(actor_id)),
            payload=payload,
        )
        event_json = EventEnvelopeJson.from_envelope(env)
        self._event_store.append(event_json)
        return event_json

    def start_chain(
        self,
        *,
        kind: str,
        actor_id: str,
        t0_seconds: int,
        t0_at: datetime | None = None,
        omen_interval_seconds: int,
        abort_probability: float,
        grant_count: int,
        seed: int,
        symbols: List[str] | None = None,
        correlation_id: UUID | None = None,
        extra_truth: Dict[str, Any] | None = None,
        now: datetime | str | None = None,
    ) -> Dict[str, Any]:
        if t0_seconds <= 0:
            raise ValueError("t0_seconds must be > 0")
        if omen_interval_seconds <= 0:
            raise ValueError("omen_interval_seconds must be > 0")
        if abort_probability < 0.0 or abort_probability > 1.0:
            raise ValueError("abort_probability must be in [0, 1]")
        if grant_count < 0:
            raise ValueError("grant_count must be >= 0")

        now = economic_now() if now is None else parse_time_utc(now, name="now")
        chain_id = str(uuid4())
        min_t0_at = now + timedelta(seconds=int(t0_seconds))
        if t0_at is None:
            t0_at = min_t0_at
        else:
            if t0_at.tzinfo is None:
                t0_at = t0_at.replace(tzinfo=timezone.utc)
            t0_at = t0_at.astimezone(timezone.utc)
            if t0_at < min_t0_at:
                raise ValueError("t0_at must be >= now + t0_seconds")
        next_omen_at = now

        truth_payload = {
            "chain_id": chain_id,
            "kind": kind,
            "system_spawn": True,  # 标识为系统生成的权威事件
            "phase": "INCUBATING",
            "t0_at": t0_at.isoformat(),
            "abort_probability": float(abort_probability),
            "symbols": symbols or [],
        }
        truth_payload.update(self._news.get_preset_news_params(kind=kind))
        if extra_truth:
            protected_truth_fields = {
                "chain_id",
                "kind",
                "system_spawn",
                "phase",
                "t0_at",
                "abort_probability",
                "symbols",
                "grant_count",
                "omen_interval_seconds",
                "seed",
                "next_publish_at",
                "next_omen_at",
                "root_card_id",
                "major_card_id",
                "current_card_id",
                "suppression_budget_grants",
                "suppression_budget_total",
            }
            for key, value in extra_truth.items():
                if key not in protected_truth_fields:
                    truth_payload[key] = value

        major_card_id, card_event_json = self._news.create_card(
            kind=kind,
            image_anchor_id=None,
            image_uri=None,
            truth_payload=truth_payload,
            symbols=symbols or [],
            tags=["chain"],
            actor_id=actor_id,
            correlation_id=correlation_id,
            **self._news_now_kwargs(self._news.create_card, now),
        )

        news_chain_db.create_news_chain(
            chain_id=chain_id,
            root_card_id=major_card_id,
            kind=kind,
            seed=seed,
            t0_at=t0_at.isoformat(),
            omen_interval_seconds=omen_interval_seconds,
            abort_probability=abort_probability,
            grant_count=grant_count,
            symbols=symbols,
            extra_truth=extra_truth,
        )
        # create_news_chain 用墙钟初始化 next_publish_at；调度语义必须用逻辑时钟，
        # 否则暂停/低速房间的链要等到墙钟追平才被 list_due_chains 选中。
        news_chain_db.update_news_chain(chain_id, next_publish_at=now.isoformat())

        corr = correlation_id or uuid4()
        chain_payload = NewsChainStartedPayload(
            chain_id=chain_id,
            major_card_id=major_card_id,
            kind=kind,
            t0_at=t0_at,
            started_at=now,
        )
        chain_envelope = EventEnvelope[NewsChainStartedPayload](
            event_type=EventType.NEWS_CHAIN_STARTED,
            occurred_at=now,
            correlation_id=corr,
            actor=EventActor(user_id=actor_id),
            payload=chain_payload,
        )
        chain_event_json = EventEnvelopeJson.from_envelope(chain_envelope)
        self._event_store.append(chain_event_json)

        return {
            "chain_id": chain_id,
            "major_card_id": major_card_id,
            "card_created_event": card_event_json,
            "chain_started_event": chain_event_json,
            "t0_at": t0_at,
        }

    async def tick(
        self,
        *,
        now: datetime | None = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        async with self._tick_lock:
            if now is None:
                now = economic_now()
            else:
                now = parse_time_utc(now, name="now")

            # 0) 定期生成新的系统新闻
            spawn_events = await self._periodic_spawn(now=now)

            # 0.4) 重评世界事实/候选剧情前提：取消、延期或替代失效分支。
            #      必须在场景卡处理前执行，失效前提不得发布成功版本。
            world_plot = await self._advance_world_plot(now=now)
            spawn_events.extend(world_plot.get("events") or [])

            # 0.5) 处理剧情树节点 (Scenario Nodes)
            scenario_events = await self._tick_scenario_cards(now=now, limit=limit)
            spawn_events.extend(scenario_events)

            # 0.6) 发布已获批且已到公开时间的企业披露（只读公开投影，不读内部事实）
            company_publications = await self._publish_company_disclosures(now=now)
            for publication in company_publications:
                spawn_events.extend(publication.get("events") or [])

            chains = await self._list_active_chains(now=now, limit=limit)

            results: List[Dict[str, Any]] = []
            for c in chains:
                results.append(await self._tick_one_chain(now=now, chain=dict(c)))

            # 0.8) 补齐已终局但中断在广播/机器人反应之前的新闻链（不重复发卡或扣配额）
            chain_recovery_events = await recover_chains(
                news=self._news,
                event_store=self._event_store,
                runner=self._commonbot_emergency_runner,
                now_kwargs=self._news_now_kwargs,
                now=now,
            )
            spawn_events.extend(chain_recovery_events)
            # 0.9) 统一情报投递层：幂等执行私投/推广/广播；本 tick 新版本可立即进入首步。
            delivery_result = await advance_engine_deliveries(self, now=now)
            spawn_events.extend(delivery_result.get("events") or [])
            # 1.0) 到期时间任务：先结算发出/到达，再执行到期判断（机器人/MM/传播/推广等）。
            #      同一 tick 新送达的材料可参与同刻到期判断；旧即时路径不产生调度任务。
            time_tasks = await asyncio.to_thread(
                self._process_news_time_tasks, now, limit
            )
            for due_event in time_tasks.get("events") or []:
                if due_event is not None:
                    spawn_events.append(due_event)

            return {
                "now": now.isoformat(), 
                "chains": results,
                "spawned_events": spawn_events,
                "company_disclosures": [
                    {k: v for k, v in publication.items() if k != "events"}
                    for publication in company_publications
                ],
                "world_plot": {
                    k: v for k, v in world_plot.items() if k != "events"
                },
                "deliveries": {k: v for k, v in delivery_result.items() if k != "events"},
                "time_tasks": {
                    k: v for k, v in time_tasks.items() if k != "events"
                },
            }

    # --- Time queue hooks (M1) ------------------------------------------------

    def _process_news_time_tasks(
        self, now: datetime, limit: int | None = None
    ) -> Dict[str, Any]:
        """Run best-effort tick hooks then execute due time tasks (worker thread)."""
        if not news_time.is_timed_mode():
            # Legacy mode keeps the historical immediate behaviour only: no
            # delayed queue processing or M2/M3 time work is driven by ticks.
            return {
                "now": now.isoformat(),
                "paused": False,
                "skipped": "legacy",
                "claimed": 0,
                "completed": 0,
                "failed": 0,
                "deferred": 0,
                "expired": 0,
                "processed": [],
                "errors": [],
                "events": [],
            }
        news_time.run_tick_hooks(now)
        handlers = news_time.default_handlers(self._commonbot_emergency_runner)
        return news_time.process_due_tasks(now=now, handlers=handlers, limit=limit)

    def pending_due_count(self, now: datetime | str | None = None) -> int:
        """Room-clock instant of tasks that are due now (for empty-room ticks)."""
        if not news_time.is_timed_mode():
            return 0
        now_dt = economic_now() if now is None else parse_time_utc(now, name="now")
        return news_time.pending_due_count(now_dt)

    async def process_due_only(
        self, now: datetime | str | None = None, limit: int | None = None
    ) -> Dict[str, Any]:
        """Process only due time work; never spawns news or advances plots.

        Used by ``NewsTickScheduler`` when no human presence is connected so
        delivered materials, promotion batches and reaction deadlines do not
        freeze in an empty room.  Returns the same event payloads as ``tick``
        under ``events``/``spawned_events``.
        """
        now_dt = economic_now() if now is None else parse_time_utc(now, name="now")
        if not news_time.is_timed_mode():
            return {
                "now": now_dt.isoformat(),
                "events": [],
                "spawned_events": [],
                "chains": [],
                "time_tasks": {"skipped": "legacy"},
            }
        time_tasks = await asyncio.to_thread(
            self._process_news_time_tasks, now_dt, limit
        )
        events = [ev for ev in (time_tasks.get("events") or []) if ev is not None]
        return {
            "now": now_dt.isoformat(),
            "events": events,
            "spawned_events": [],
            "chains": [],
            "time_tasks": {k: v for k, v in time_tasks.items() if k != "events"},
        }

    async def _advance_world_plot(self, *, now: datetime) -> Dict[str, Any]:
        """Re-evaluate world-fact plot candidates before scenario cards run.

        The service is the only writer: it cancels/defers candidates whose
        premise no longer holds, records deterministic plot-outcome markers and
        never emits a candidate's success version itself.  Failure of this
        optional pre-pass must not stop the rest of the news tick.
        """
        from ifrontier.services import world_facts

        def _advance() -> Dict[str, Any]:
            return world_facts.advance_plot(
                now=now,
                event_store=self._event_store,
                news_service=self._news,
            )

        try:
            return await asyncio.to_thread(_advance)
        except Exception:
            _log.exception("World plot advancement step failed")
            return {
                "now": now.isoformat(),
                "evaluated": [],
                "cancelled": [],
                "deferred": [],
                "events": [],
            }

    async def _publish_company_disclosures(self, *, now: datetime) -> List[Dict[str, Any]]:
        """Connects approved company disclosures to the public news feed.

        The logical tick snapshot drives publication time, not the wall clock.
        The existing common-bot emergency runner is the only reaction consumer;
        the adapter keeps the whole step retry-safe by ``disclosure_id``.
        """
        from ifrontier.services import company_news

        def _publish():
            if news_time.is_timed_mode():
                # timed: 只记录入队，到期由 time queue 触发判断；不在此刻产生订单。
                reactor = news_time.enqueue_reactor(
                    self._commonbot_emergency_runner, now=now, force=True
                )
            else:
                reactor = lambda event: self._commonbot_emergency_runner.maybe_react(
                    broadcast_event=event, force=True
                )
            return company_news.publish_ready_company_disclosures(
                now=now,
                news_service=self._news,
                event_store=self._event_store,
                reactor=reactor,
            )

        try:
            outcomes = await asyncio.to_thread(_publish)
        except Exception:
            _log.exception("Company disclosure publication step failed")
            return []

        summaries: List[Dict[str, Any]] = []
        for outcome in outcomes:
            broadcast_event = getattr(outcome, "broadcast_event", None)
            if broadcast_event is not None:
                news_time.notify_broadcast_hooks(
                    broadcast_event=broadcast_event,
                    delivered_count=int(
                        (broadcast_event.payload or {}).get("delivered_count") or 0
                    ),
                    now=now,
                )
            # A tick reports work it actually performed; already-published
            # disclosures are the normal steady-state and would otherwise flood
            # the tick result on every pass.
            if outcome.status == company_news.STATUS_ALREADY_PUBLISHED:
                continue
            summaries.append(
                {
                    "disclosure_id": outcome.disclosure_id,
                    "symbol": outcome.symbol,
                    "state": outcome.state,
                    "status": outcome.status,
                    "card_id": outcome.card_id,
                    "variant_id": outcome.variant_id,
                    "reacted": outcome.reacted,
                    "error": outcome.error,
                    "events": [
                        event.model_dump(mode="json") for event in outcome.events
                    ],
                }
            )
        return summaries

    async def _periodic_spawn(self, *, now: datetime) -> List[Dict[str, Any]]:
        """系统自动投放逻辑：每隔一段时间尝试生成一条新闻"""
        spawned_events: List[Dict[str, Any]] = []
        verbose = str(os.getenv("IF_SCHEDULER_VERBOSE") or "").strip().lower() in {"1", "true", "yes", "on"}
        
        # 1) 小新闻投放 (可配置间隔)
        if self._last_small_news_at is None or (now - self._last_small_news_at).total_seconds() >= self._small_news_interval_seconds:
            self._last_small_news_at = now
            kind = py_random.choices(["RUMOR", "LEAK", "ANALYST_REPORT"], weights=[0.34, 0.28, 0.38], k=1)[0]
            from ifrontier.infra.sqlite.securities import list_securities
            secs = await asyncio.to_thread(lambda: [s.symbol for s in list_securities(status="TRADABLE")])
            if secs:
                target_symbol = py_random.choice(secs)
                text = self._news.get_preset_template(kind=kind, symbols=[target_symbol])
                params = self._news.get_preset_news_params(kind=kind)

                # 按预置参数控制方向分布，保持长期更均衡
                dir_weights = params.get("direction_weights") or {"UP": 0.34, "DOWN": 0.34, "STABLE": 0.32}
                impact_direction = py_random.choices(
                    ["UP", "DOWN", "STABLE"],
                    weights=[
                        float(dir_weights.get("UP") or 0.34),
                        float(dir_weights.get("DOWN") or 0.34),
                        float(dir_weights.get("STABLE") or 0.32),
                    ],
                    k=1,
                )[0]
                
                # 增加 kind 信息，方便机器人识别新闻类型
                truth_payload = {
                    "system_spawn": True, 
                    "direction": impact_direction,
                    "kind": kind,
                    "intensity": float(params.get("intensity") or 0.45),
                    "ttl_seconds": int(params.get("ttl_seconds") or 1800),
                    "reliability_prior": float(params.get("reliability_prior") or 0.5),
                    "deception_risk": float(params.get("deception_risk") or 0.45),
                    "worldview": str(params.get("worldview") or "cyberpunk_daily_flow"),
                    "market_bias": float(params.get("market_bias") or 0.0),
                }
                
                card_id, card_ev = self._news.create_card(
                    kind=kind,
                    image_anchor_id=None,
                    image_uri=None,
                    truth_payload=truth_payload,
                    symbols=[target_symbol],
                    tags=["system_spawn"],
                    actor_id="system",
                    **self._news_now_kwargs(self._news.create_card, now),
                )
                variant_id, var_ev = self._news.emit_variant(
                    card_id=card_id,
                    author_id="system",
                    text=text,
                    **self._news_now_kwargs(self._news.emit_variant, now),
                )
                spawned_events.append(card_ev.model_dump(mode="json"))
                spawned_events.append(var_ev.model_dump(mode="json"))
                
                users = self._news.list_users(limit=5000)
                if users:
                    # 随机挑选 1-5 个幸运玩家投递
                    lucky_ones = py_random.sample(users, min(len(users), py_random.randint(1, 5)))
                    for uid in lucky_ones:
                        _deliv_id, deliv_ev = self._news.deliver_variant(
                            variant_id=variant_id,
                            to_player_id=str(uid),
                            from_actor_id="system",
                            visibility_level="NORMAL",
                            delivery_reason="SYSTEM_SPAWN",
                            **self._news_now_kwargs(self._news.deliver_variant, now),
                        )
                        spawned_events.append(deliv_ev.model_dump(mode="json"))
                        if deliv_ev is not None:
                            news_time.notify_delivery_hooks(
                                delivery_event=deliv_ev, now=now
                            )
                        
                        if news_time.is_timed_mode():
                            # timed: 先记录收件并入队，到期再判断（不在送达同刻下单）。
                            news_time.schedule_delivery_reaction(
                                self._commonbot_emergency_runner,
                                delivery_event=deliv_ev,
                                now=now,
                            )
                        else:
                            # 立即触发机器人对该投递的反应
                            emergency_events = await self._commonbot_emergency_runner.react_to_delivery(delivery_event=deliv_ev)
                            for eev in emergency_events:
                                spawned_events.append(eev.model_dump(mode="json"))
                            
                    if verbose:
                        _log.info("Spawned %s for %s to %d users. Bias: %s", kind, target_symbol, len(lucky_ones), impact_direction)

        # 2) 重大事件链投放 (每 600s 触发)
        if self._last_chain_at is None or (now - self._last_chain_at).total_seconds() >= self._chain_interval_seconds:
            self._last_chain_at = now
            kind = py_random.choice(["MAJOR_EVENT", "WORLD_EVENT"])
            from ifrontier.infra.sqlite.securities import list_securities
            from ifrontier.domain.assets.profile import get_profile
            
            all_secs = await asyncio.to_thread(list_securities, status="TRADABLE")
            if all_secs:
                # 核心联动逻辑：
                # 1. WAR (战争) -> MILITARY/ENERGY (UP), FINANCE/CONSUMER/LOGISTICS (DOWN)
                # 2. TECH_BREAKTHROUGH (技术突破) -> TECH/HEALTHCARE (UP), ENERGY (UP)
                # 3. FINANCIAL_CRISIS (金融危机) -> FINANCE (DOWN), CONSUMER/TECH (DOWN), MILITARY (STABLE)
                # 4. ENERGY_SHORTAGE (能源荒) -> ENERGY (UP), LOGISTICS/TECH (DOWN), CONSUMER (DOWN)
                # 5. BIO_HAZARD (生化危机) -> HEALTHCARE (UP), CONSUMER/LOGISTICS (DOWN), TECH (STABLE)
                
                theme = py_random.choices(
                    [
                        "WAR",
                        "FINANCIAL_CRISIS",
                        "ENERGY_SHORTAGE",
                        "BIO_HAZARD",
                        "TECH_BREAKTHROUGH",
                        "PEACE_DIVIDEND",
                        "TRADE_PACT",
                        "INFRA_RECOVERY",
                    ],
                    # 总体上保持多空均衡，避免长期系统性偏空
                    weights=[0.12, 0.12, 0.11, 0.10, 0.18, 0.13, 0.12, 0.12],
                    k=1,
                )[0]
                target_symbols = []
                impact_map = {} # symbol -> direction
                
                # 将同步 get_profile 调用包裹在线程池中执行
                def _select_symbols_by_theme(securities, selected_theme):
                    _target_symbols = []
                    _impact_map = {}
                    for s in securities:
                        prof = get_profile(s.symbol)
                        if prof:
                            if selected_theme == "WAR":
                                if prof.sector in ["MILITARY", "ENERGY"]:
                                    _impact_map[s.symbol] = "UP"
                                    _target_symbols.append(s.symbol)
                                elif prof.sector in ["FINANCE", "CONSUMER", "LOGISTICS"]:
                                    _impact_map[s.symbol] = "DOWN"
                                    _target_symbols.append(s.symbol)
                            elif selected_theme == "PEACE_DIVIDEND":
                                if prof.sector in ["FINANCE", "CONSUMER", "LOGISTICS"]:
                                    _impact_map[s.symbol] = "UP"
                                    _target_symbols.append(s.symbol)
                                elif prof.sector in ["MILITARY", "ENERGY"]:
                                    _impact_map[s.symbol] = "DOWN"
                                    _target_symbols.append(s.symbol)
                            elif selected_theme == "TRADE_PACT":
                                if prof.sector in ["LOGISTICS", "TECH", "CONSUMER"]:
                                    _impact_map[s.symbol] = "UP"
                                    _target_symbols.append(s.symbol)
                                elif prof.sector == "ENERGY":
                                    _impact_map[s.symbol] = "DOWN"
                                    _target_symbols.append(s.symbol)
                            elif selected_theme == "INFRA_RECOVERY":
                                if prof.sector in ["ENERGY", "LOGISTICS", "FINANCE"]:
                                    _impact_map[s.symbol] = "UP"
                                    _target_symbols.append(s.symbol)
                                elif prof.sector == "MILITARY":
                                    _impact_map[s.symbol] = "STABLE"
                                    _target_symbols.append(s.symbol)
                            elif selected_theme == "TECH_BREAKTHROUGH":
                                if prof.sector in ["TECH", "HEALTHCARE", "ENERGY"]:
                                    _impact_map[s.symbol] = "UP"
                                    _target_symbols.append(s.symbol)
                            elif selected_theme == "FINANCIAL_CRISIS":
                                if prof.sector == "FINANCE":
                                    _impact_map[s.symbol] = "DOWN"
                                    _target_symbols.append(s.symbol)
                                elif prof.sector in ["CONSUMER", "TECH"]:
                                    _impact_map[s.symbol] = "DOWN"
                                    _target_symbols.append(s.symbol)
                            elif selected_theme == "ENERGY_SHORTAGE":
                                if prof.sector == "ENERGY":
                                    _impact_map[s.symbol] = "UP"
                                    _target_symbols.append(s.symbol)
                                elif prof.sector in ["LOGISTICS", "TECH", "CONSUMER"]:
                                    _impact_map[s.symbol] = "DOWN"
                                    _target_symbols.append(s.symbol)
                            elif selected_theme == "BIO_HAZARD":
                                if prof.sector == "HEALTHCARE":
                                    _impact_map[s.symbol] = "UP"
                                    _target_symbols.append(s.symbol)
                                elif prof.sector in ["CONSUMER", "LOGISTICS"]:
                                    _impact_map[s.symbol] = "DOWN"
                                    _target_symbols.append(s.symbol)
                    return _target_symbols, _impact_map
                
                target_symbols, impact_map = await asyncio.to_thread(_select_symbols_by_theme, all_secs, theme)
                
                if not target_symbols:
                    target_symbols = [py_random.choice(all_secs).symbol]
                    impact_map[target_symbols[0]] = py_random.choice(["UP", "DOWN"])

                # 限制参与标的数量，避免刷屏，但增加到 6 个以体现连锁反应
                target_symbols = py_random.sample(target_symbols, min(len(target_symbols), 6))
                final_impact_map = {s: impact_map[s] for s in target_symbols}

                if verbose:
                    _log.info("Starting system chain: %s (%s) for %s", kind, theme, target_symbols)
                res = self.start_chain(
                    kind=kind,
                    actor_id="system",
                    t0_seconds=py_random.randint(60, 300), # 1-5 分钟后爆发
                    omen_interval_seconds=py_random.randint(20, 45),
                    abort_probability=0.15,
                    grant_count=py_random.randint(3, 8),
                    seed=py_random.randint(1, 1000000),
                    symbols=target_symbols,
                    extra_truth={
                        "theme": theme,
                        "impact_map": final_impact_map,
                        **self._news.get_preset_news_params(kind=kind, theme=theme),
                    },
                    now=now,
                )
                spawned_events.append(res["card_created_event"].model_dump(mode="json"))
                spawned_events.append(res["chain_started_event"].model_dump(mode="json"))

        return spawned_events

    async def _tick_scenario_cards(
        self, *, now: datetime | None = None, limit: int = 50
    ) -> List[Dict[str, Any]]:
        """处理基于剧情树（scenario）定义的定时、依赖、概率触发逻辑"""
        from ifrontier.infra.sqlite import news as news_db
        from ifrontier.services import scenario_rules as rules

        if now is None:
            now = economic_now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        now = now.astimezone(timezone.utc)
        limit = int(limit)
        if limit <= 0:
            return []

        events: List[Dict[str, Any]] = []
        acted = 0
        page_size = max(1, limit)
        prev_cursor: tuple[str, str] | None = None
        cursor: tuple[str, str] | None = None

        # Register authored delivery plans before cards so plans own their broadcast.
        await prepare_delivery_plans()

        async def _fetch_pending(after: tuple[str, str] | None) -> List[Any]:
            after_s = after[0] if after else None
            after_c = after[1] if after else None
            try:
                return await asyncio.to_thread(
                    news_db.list_pending_scenario_cards,
                    limit=page_size,
                    after_scheduled_at=after_s,
                    after_card_id=after_c,
                )
            except TypeError:
                # 兼容只接受 limit 的旧实现/测试替身，避免分页参数破坏调用。
                if after is None:
                    return await asyncio.to_thread(
                        news_db.list_pending_scenario_cards, limit=page_size
                    )
                return []

        async def _handle_failure(card: Any, decision: Any, *, now: datetime) -> None:
            events.extend(
                await emit_scenario_failure(
                    news=self._news,
                    event_store=self._event_store,
                    now_kwargs=self._news_now_kwargs,
                    card=card,
                    failure_text=decision.failure_text,
                    reason=decision.reason,
                    now=now,
                )
            )

        # 0) Converge decisions interrupted by a crash/restart before fetching
        #    new candidates.  Stale claims are released for a clean retry.
        events.extend(
            await recover_scenario_cards(
                news=self._news,
                event_store=self._event_store,
                runner=self._commonbot_emergency_runner,
                now_kwargs=self._news_now_kwargs,
                now=now,
                limit=limit,
            )
        )

        while acted < limit:
            pending = await _fetch_pending(cursor)
            if not pending:
                break

            for card in pending:
                if acted >= limit:
                    break
                if card.activated_at is not None:
                    continue
                if not card.scheduled_at:
                    continue
                try:
                    t_str = str(card.scheduled_at)
                    if t_str.endswith("Z"):
                        t_str = t_str[:-1] + "+00:00"
                    sched_at = datetime.fromisoformat(t_str)
                    if sched_at.tzinfo is None:
                        sched_at = sched_at.replace(tzinfo=timezone.utc)
                    sched_at = sched_at.astimezone(timezone.utc)
                except Exception:
                    _log.warning(
                        "Invalid scheduled_at format for card %s: %s",
                        card.card_id,
                        card.scheduled_at,
                    )
                    continue
                if now < sched_at:
                    continue

                # Exclusive outcome group: once a sibling succeeded, suppress
                # this pending branch with a recorded reason (same tick or later).
                block_state = await try_exclusive_group_block(
                    card_id=card.card_id, now=now, event_store=self._event_store
                )
                if block_state != "not_blocked":
                    acted += block_state == "blocked"
                    continue

                prereq = await asyncio.to_thread(rules.evaluate_prerequisites, card, now=now)
                if prereq.action == "wait":
                    continue

                claimed = await asyncio.to_thread(news_db.claim_scenario_card, card.card_id)
                if not claimed:
                    _log.info("Scenario Card %s already claimed by another tick", card.card_id)
                    continue

                if prereq.action == "blocked":
                    await asyncio.to_thread(
                        news_db.mark_scenario_outcome, card.card_id, "SUPPRESSED"
                    )
                    await asyncio.to_thread(
                        news_db.suppress_news,
                        card.card_id,
                        prereq.reason or "PARENT_FAILED",
                    )
                    await asyncio.to_thread(
                        append_scenario_settled,
                        self._event_store,
                        card.card_id,
                        "SUPPRESSED",
                        None,
                        now,
                    )
                    acted += 1
                    continue

                decision = await asyncio.to_thread(rules.evaluate_due_card, card, now=now)
                if decision.action != "success":
                    try:
                        await _handle_failure(card, decision, now=now)
                    except Exception:
                        _log.exception("Scenario Card %s failure emission error", card.card_id)
                        # The FAILURE outcome (or at least the claimed row) is
                        # already persisted; leave the card for the recovery
                        # pass instead of silently suppressing a report that
                        # may only have failed to broadcast.
                    acted += 1
                    continue

                _log.info(
                    "Activating scenario card %s (kind=%s, scenario=%s)",
                    card.card_id,
                    card.kind,
                    card.scenario_id,
                )
                text = card.text or self._news.get_preset_template(
                    kind=card.kind, symbols=card.symbols
                )
                try:
                    variant_id, var_ev = await self._emit_scenario_variant(
                        card=card, text=text, now=now
                    )
                except Exception:
                    await asyncio.to_thread(news_db.release_scenario_card, card.card_id)
                    raise
                await asyncio.to_thread(news_db.mark_scenario_outcome, card.card_id, "SUCCESS")
                events.append(var_ev.model_dump(mode="json"))

                events.extend(await broadcast_scenario_success(
                    news=self._news, runner=self._commonbot_emergency_runner,
                    now_kwargs=self._news_now_kwargs, card=card,
                    variant_id=variant_id, now=now,
                ))
                await asyncio.to_thread(
                    append_scenario_settled,
                    self._event_store,
                    card.card_id,
                    "SUCCESS",
                    variant_id,
                    now,
                )
                acted += 1

            last = pending[-1]
            new_cursor = (str(last.scheduled_at or ""), str(last.card_id or ""))
            if len(pending) < page_size:
                break
            if prev_cursor is not None and new_cursor <= prev_cursor:
                break
            prev_cursor = new_cursor
            cursor = new_cursor

        return events

    async def _emit_scenario_variant(
        self, *, card: Any, text: str, now: datetime
    ) -> tuple[str, EventEnvelopeJson]:
        """Emit one runtime scenario version and bind authored guidance atomically.

        The variant row/event and the system-guidance issuance rows share one
        transaction: either both commit or neither does.  Registration is
        idempotent for one exact runtime ``variant_id`` and only trusts the
        room's frozen world-template snapshot, so a retry restart or player
        rewrite cannot attach or copy privileged reactions.
        """
        def _emit_and_bind() -> tuple[str, EventEnvelopeJson]:
            from ifrontier.infra.sqlite.db import transaction
            from ifrontier.services.system_guidance import register_issued_guidance

            with transaction():
                variant_id, var_ev = self._news.emit_variant(
                    card_id=card.card_id,
                    author_id=card.publisher_id or "system",
                    text=text,
                    **self._news_now_kwargs(self._news.emit_variant, now),
                )
                register_issued_guidance(
                    card=card,
                    variant_id=variant_id,
                    issued_at=now,
                    event_store=self._event_store,
                )
                return variant_id, var_ev

        return await asyncio.to_thread(_emit_and_bind)


    def _create_omen_round(
        self,
        *,
        chain_id: str,
        round_at: datetime,
        t0_at: datetime,
        now: datetime,
        kind: str,
        symbols: List[str],
        signal_class: str,
        signal_strength: int,
        chain_impact_map: Dict[str, Any],
        requested: int,
        omen_interval_seconds: int,
    ) -> Dict[str, Any]:
        """Atomically create one omen round and consume suppression quota once.

        The OMEN card carries ``omen_round`` (the persisted next-omen timestamp)
        and ``omen_suppressed``.  A retry after a crash finds the same round,
        reuses its card/version, does not consume quota again, and only fills
        missing deliveries.  The schedule is advanced by the caller *after*
        deliveries so an interrupted round stays due until it is delivered.
        """
        from ifrontier.infra.sqlite.db import transaction

        next_omen_at = now + timedelta(seconds=int(omen_interval_seconds))
        with transaction() as conn:
            conn.execute(
                "UPDATE news_chains SET grant_count = grant_count WHERE chain_id = ?",
                (chain_id,),
            )
            existing = _find_omen_round_card(chain_id, round_at)
            if existing is not None:
                variant_id = existing.get("variant_id")
                variant_event = None
                if not variant_id:
                    # Card survived without its version (partial legacy state):
                    # attach the version without consuming quota or a new card.
                    omen_text = self._news.get_preset_template(kind="OMEN", symbols=symbols)
                    variant_id, variant_event = self._news.emit_variant(
                        card_id=existing["card_id"],
                        author_id="system",
                        text=omen_text,
                        parent_variant_id=None,
                        influence_cost=0.0,
                        risk_roll=None,
                        correlation_id=None,
                        **self._news_now_kwargs(self._news.emit_variant, now),
                    )
                record = news_chain_db.get_news_chain(chain_id)
                return {
                    "created": False,
                    "card_id": existing["card_id"],
                    "variant_id": variant_id,
                    "suppressed": int(existing["truth"].get("omen_suppressed") or 0),
                    "suppression_left": float(record.suppression_budget_grants if record else 0),
                    "next_omen_at": str(
                        existing["truth"].get("omen_next_at") or next_omen_at.isoformat()
                    ),
                    "card_event": None,
                    "variant_event": variant_event,
                }

            suppressed, suppression_left = news_chain_db.consume_suppression_budget(
                chain_id=chain_id, requested=int(requested)
            )
            omen_truth = {
                "chain_id": chain_id,
                "kind": "OMEN",
                "system_spawn": True,
                "signal_class": signal_class,
                "signal_strength": int(signal_strength),
                "t_minus_seconds": int((t0_at - now).total_seconds()),  # 后台可见，文本不可见
                "omen_round": round_at.isoformat(),
                "omen_suppressed": int(suppressed),
                "omen_next_at": next_omen_at.isoformat(),
            }
            omen_truth.update(self._news.get_preset_news_params(kind="OMEN"))
            if chain_impact_map:
                omen_truth["impact_map"] = chain_impact_map

            omen_card_id, omen_card_event = self._news.create_card(
                kind="OMEN",
                image_anchor_id=None,
                image_uri=None,
                truth_payload=omen_truth,
                symbols=symbols,
                tags=["omen"],
                actor_id="system",
                correlation_id=None,
                **self._news_now_kwargs(self._news.create_card, now),
            )
            omen_text = self._news.get_preset_template(kind="OMEN", symbols=symbols)
            omen_variant_id, omen_variant_event = self._news.emit_variant(
                card_id=omen_card_id,
                author_id="system",
                text=omen_text,
                parent_variant_id=None,
                influence_cost=0.0,
                risk_roll=None,
                correlation_id=None,
                **self._news_now_kwargs(self._news.emit_variant, now),
            )
        return {
            "created": True,
            "card_id": omen_card_id,
            "variant_id": omen_variant_id,
            "suppressed": int(suppressed),
            "suppression_left": float(suppression_left),
            "next_omen_at": next_omen_at.isoformat(),
            "card_event": omen_card_event,
            "variant_event": omen_variant_event,
        }

    async def _tick_one_chain(self, *, now: datetime, chain: Dict[str, Any]) -> Dict[str, Any]:
        chain_id = str(chain["chain_id"])
        major_card_id = str(chain.get("major_card_id") or chain.get("root_card_id"))
        kind = str(chain["kind"])
        phase = str(chain["phase"])
        t0_at = datetime.fromisoformat(str(chain["t0_at"]))
        next_omen_at = datetime.fromisoformat(str(chain.get("next_omen_at") or chain.get("next_publish_at")))
        omen_interval_seconds = int(chain["omen_interval_seconds"])
        abort_probability = float(chain["abort_probability"])
        # 名额独立存储；0 名额时不能回退使用 suppression_budget_grants
        grant_count = max(0, int(chain.get("grant_count") or 0))
        seed = int(chain["seed"])
        raw_symbols = chain.get("symbols") or []
        if isinstance(raw_symbols, str):
            try:
                raw_symbols = json.loads(raw_symbols)
            except (json.JSONDecodeError, TypeError):
                raw_symbols = []
        symbols = [str(s) for s in raw_symbols] if isinstance(raw_symbols, list) else []

        rnd = py_random.Random(f"{chain_id}:{seed}")

        out: Dict[str, Any] = {"chain_id": chain_id, "actions": []}

        if phase != "INCUBATING":
            return out

        # 1) Emit omen(s) up to now, but do not advance beyond T0
        if now >= next_omen_at and now < t0_at:
            round_at = next_omen_at
            signal_class = rnd.choice(["DIPLOMACY", "MOBILIZATION", "LOGISTICS"])
            candidates: List[str] = []
            if grant_count > 0:
                raw_users = await asyncio.to_thread(self._news.list_users, limit=5000)
                candidates = self._eligible_grant_candidates(raw_users)
                rnd.shuffle(candidates)

            requested = min(len(candidates), grant_count) if grant_count > 0 else 0
            signal_strength = int(rnd.randint(1, 3))
            round_state = await asyncio.to_thread(
                self._create_omen_round,
                chain_id=chain_id,
                round_at=round_at,
                t0_at=t0_at,
                now=now,
                kind=kind,
                symbols=symbols,
                signal_class=signal_class,
                signal_strength=signal_strength,
                chain_impact_map=chain.get("impact_map") or {},
                requested=int(requested),
                omen_interval_seconds=omen_interval_seconds,
            )
            omen_card_id = str(round_state["card_id"])
            omen_variant_id = str(round_state["variant_id"])
            suppressed = int(round_state["suppressed"])
            suppression_left = float(round_state["suppression_left"])
            effective_grant_count = max(0, int(requested) - int(suppressed))

            delivered_to: List[str] = []
            omen_events: List[Dict[str, Any]] = []
            if round_state.get("card_event") is not None:
                omen_events.append(round_state["card_event"].model_dump(mode="json"))
            if round_state.get("variant_event") is not None:
                omen_events.append(round_state["variant_event"].model_dump(mode="json"))
            if effective_grant_count > 0:
                for to_player_id in candidates[:effective_grant_count]:
                    _deliv_id, deliv_ev = await asyncio.to_thread(
                        self._news.deliver_variant,
                        variant_id=omen_variant_id,
                        to_player_id=to_player_id,
                        from_actor_id="system",
                        visibility_level="NORMAL",
                        delivery_reason="SYSTEM_GRANT",
                        correlation_id=None,
                        **self._news_now_kwargs(self._news.deliver_variant, now),
                    )
                    delivered_to.append(to_player_id)
                    if deliv_ev is not None:
                        omen_events.append(deliv_ev.model_dump(mode="json"))
                        news_time.notify_delivery_hooks(
                            delivery_event=deliv_ev, now=now
                        )
                    # 立即触发机器人对该投递的反应（如果是机器人）
                    if deliv_ev is not None:
                        if news_time.is_timed_mode():
                            news_time.schedule_delivery_reaction(
                                self._commonbot_emergency_runner,
                                delivery_event=deliv_ev,
                                now=now,
                            )
                        else:
                            await self._commonbot_emergency_runner.react_to_delivery(
                                delivery_event=deliv_ev
                            )

            await asyncio.to_thread(
                news_chain_db.update_next_omen,
                chain_id=chain_id,
                next_omen_at=str(round_state["next_omen_at"]),
            )

            out["actions"].append(
                {
                    "type": "omen_emitted",
                    "omen_card_id": omen_card_id,
                    "omen_variant_id": omen_variant_id,
                    "delivered_to": delivered_to,
                    "suppressed": int(suppressed),
                    "suppression_left": float(suppression_left),
                    "events": omen_events,
                }
            )

        # 2) Resolve at T0
        if now >= t0_at:
            aborted = rnd.random() < abort_probability
            if not aborted:
                final_text = self._news.get_preset_template(kind=kind, symbols=symbols)
            else:
                final_text = f"计划中的 {kind} 事件由于未知干扰已流产。"

            final = await asyncio.to_thread(
                finalize_chain_round,
                news=self._news,
                event_store=self._event_store,
                now_kwargs=self._news_now_kwargs,
                chain_id=chain_id,
                major_card_id=major_card_id,
                kind=kind,
                now=now,
                abort_probability=abort_probability,
                aborted=aborted,
                final_text=final_text,
                theme=chain.get("theme") or None,
                impact_map=chain.get("impact_map") or None,
            )
            outcome = str(final.get("outcome") or ("ABORTED" if aborted else "RESOLVED"))
            if final.get("already_finalized"):
                out["actions"].append(
                    {
                        "type": "resolved",
                        "outcome": outcome,
                        "already_finalized": True,
                        "events": [],
                    }
                )
                return out
            final_variant_id = str(final.get("final_variant_id") or "")
            final_event_dicts = [
                event.model_dump(mode="json")
                for event in (final.get("events") or [])
                if event is not None
            ]

            broadcasted = 0
            broadcast_event: EventEnvelopeJson | None = None
            emergency_events: List[EventEnvelopeJson] = []
            # v0：重大事件在 T0 强制全局广播（内容一致）
            if kind in CHAIN_BROADCAST_KINDS and hasattr(self._news, "broadcast_variant"):
                broadcasted, broadcast_event = await asyncio.to_thread(
                    self._news.broadcast_variant,
                    variant_id=final_variant_id,
                    channel="GLOBAL_MANDATORY",
                    visibility_level="NORMAL",
                    actor_id="system",
                    limit_users=5000,
                    correlation_id=chain_broadcast_correlation_id(chain_id),
                    **self._news_now_kwargs(self._news.broadcast_variant, now),
                )
                if broadcast_event is not None:
                    news_time.notify_broadcast_hooks(
                        broadcast_event=broadcast_event,
                        delivered_count=int(broadcasted or 0),
                        now=now,
                    )
                    if news_time.is_timed_mode():
                        news_time.schedule_broadcast_reactions(
                            self._commonbot_emergency_runner,
                            broadcast_event=broadcast_event,
                            now=now,
                            force=True,
                        )
                    else:
                        emergency_events = self._commonbot_emergency_runner.maybe_react(
                            broadcast_event=broadcast_event,
                            force=True,
                        )
            # Mark the notification step complete so a restart cannot announce
            # the same event or run its bots a second time.
            await asyncio.to_thread(append_chain_notified, self._event_store, chain_id, now)

            out["actions"].append(
                {
                    "type": "resolved",
                    "outcome": outcome,
                    "final_variant_id": final_variant_id,
                    "broadcasted": broadcasted,
                    "events": [
                        *final_event_dicts,
                        broadcast_event.model_dump(mode="json") if broadcast_event else None,
                    ],
                    "emergency_events": [e.model_dump(mode="json") for e in emergency_events],
                }
            )

        return out

    async def _list_active_chains(self, *, now: datetime, limit: int = 50) -> List[Dict[str, Any]]:
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        now = now.astimezone(timezone.utc)

        return await asyncio.to_thread(
            news_chain_db.list_due_chains,
            now=now.isoformat(),
            limit=limit
        )

    @staticmethod
    def _create_chain_tx(tx, params: Dict[str, Any]) -> None:
        # 允许存储额外的真相数据（如 impact_map）
        import json
        extra_json = json.dumps(params.get("extra_truth") or {}, ensure_ascii=False)
        tx.run(
            """
            MERGE (ch:NewsChain {chain_id: $chain_id})
            SET ch.major_card_id = $major_card_id,
                ch.kind = $kind,
                ch.phase = $phase,
                ch.created_at = $created_at,
                ch.t0_at = $t0_at,
                ch.next_omen_at = $next_omen_at,
                ch.omen_interval_seconds = $omen_interval_seconds,
                ch.abort_probability = $abort_probability,
                ch.grant_count = $grant_count,
                ch.seed = $seed,
                ch.symbols = $symbols,
                ch.extra_truth_json = $extra_json
            """,
            **{**params, "extra_json": extra_json},
        )

    async def _consume_suppression_budget(self, *, chain_id: str, signal_class: str, requested: int) -> tuple[int, float]:
        return await asyncio.to_thread(
            news_chain_db.consume_suppression_budget,
            chain_id=chain_id,
            requested=int(requested)
        )

    @staticmethod
    def _eligible_grant_candidates(users: List[Any] | None) -> List[str]:
        """去重、去空、排除 system 后的候选接收者。"""
        seen: set[str] = set()
        result: List[str] = []
        for raw in users or []:
            if raw is None:
                continue
            user_id = str(raw).strip()
            if not user_id:
                continue
            if user_id.lower() == "system":
                continue
            if user_id in seen:
                continue
            seen.add(user_id)
            result.append(user_id)
        return result

    @staticmethod
    def _update_next_omen_tx(tx, params: Dict[str, Any]) -> None:
        # This is now handled by news_chain_db.update_next_omen
        pass

    @staticmethod
    def _resolve_chain_tx(tx, params: Dict[str, Any]) -> None:
        # This is now handled by news_chain_db.resolve_chain
        pass
