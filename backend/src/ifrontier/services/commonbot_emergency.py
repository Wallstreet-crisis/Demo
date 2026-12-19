from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from uuid import UUID, uuid4

from ifrontier.core.logger import get_logger
from ifrontier.domain.events.envelope import EventEnvelopeJson
from ifrontier.domain.events.types import EventType
from ifrontier.infra.sqlite.event_store import SqliteEventStore

_log = get_logger(__name__)
from ifrontier.services.commonbot import run_commonbot_for_earnings
from ifrontier.services.commonbot_context import (
    CommonBotMarketTrends,
    CommonBotSharedContext,
    build_context_from_account_snapshot,
    load_account_snapshot,
)
from ifrontier.services.market_analytics import get_quote
from ifrontier.services.game_time import economic_now, load_game_time_config_from_env
from ifrontier.services.market_session import MarketPhase, get_market_session
from ifrontier.infra.sqlite.market import get_price_series
from ifrontier.services.news import NewsService
from ifrontier.services.matching import submit_limit_order, submit_market_order
from ifrontier.services.news_intelligence import (
    NewsIntelligenceEngine,
    ReaderView,
    build_reader_view,
)


_DEFAULT_SYMBOLS = ["BLUEGOLD", "MARS_GEN", "CIVILBANK", "NEURALINK"]
_ROBOT_VISIBLE_KIND_FIELDS = ("kind",)


@dataclass(frozen=True)
class CommonBotCohortConfig:
    cohort_id: str
    bot_id: str
    account_id: str
    use_llm: bool
    is_insider: bool = False
    max_news_items: int = 10
    rumor_sensitivity: float = 1.0
    risk_appetite: float = 1.0
    llm_preference: float = 0.2
    # Cheap personality traits: "trader" / "retail" / "institution" for
    # guidance role matching, and "follow" / "contrarian" for how the same
    # reader-visible material is judged.  Defaults preserve existing bots.
    persona: str = ""
    judgment_mode: str = "follow"
    # M1 delayed reactions: ordinary cohorts react in 12-24s, slower
    # institution cohorts in 28-55s (configurable per cohort/env).  Legacy
    # immediate calls keep delay=0.  ``conflict_hold`` lets a cheap bot pause
    # when its actually-received same-source materials contradict each other;
    # set it False for a deliberately dumb follower.
    reaction_delay_class: str = ""
    reaction_delay_min: Optional[float] = None
    reaction_delay_max: Optional[float] = None
    conflict_hold: bool = True
    conflict_hold_threshold: float = 0.55
    conflict_hold_bias_floor: float = 0.18
    # Design 28 / M2.3: cheap, deterministic same-source conflict strategies.
    # "conflict_hold" (default) keeps all received versions for the existing
    # conflict-hold rule; "first_arrival" / "latest_arrival" compare only the
    # earliest/latest received version of the trigger's source group so that
    # different cohorts can disagree without reading hidden truth or LLM calls.
    attention_style: str = "conflict_hold"


@dataclass(frozen=True)
class _PendingMarketOpenReaction:
    correlation_id: UUID
    reader: ReaderView


def _cohort_persona(cohort: CommonBotCohortConfig) -> str:
    raw = str(cohort.persona or "").strip().lower()
    if raw in {"retail", "institution", "trader"}:
        return raw
    cid = str(cohort.cohort_id or "").lower()
    if cid.startswith("ret") or "retail" in cid:
        return "retail"
    if cid.startswith("inst") or "institution" in cid:
        return "institution"
    return "trader"


def _reader_visible_material(reader: ReaderView) -> Dict[str, Any]:
    """Only what the reader may lawfully use; hidden truth/risk never enters."""
    return {
        "variant_id": reader.variant_id,
        "card_id": reader.source_group,
        "kind": reader.kind,
        "text": reader.text,
        "visible_claim": reader.visible_claim,
        "claim_text": reader.claim_text,
        "claim_panel": reader.claim_panel,
        "symbols": list(reader.symbols),
        "author_id": reader.author_id,
        "mutation_depth": reader.mutation_depth,
        "published_at": reader.published_at,
    }


class CommonBotEmergencyRunner:
    def __init__(
        self,
        *,
        news: NewsService,
        event_store: SqliteEventStore,
        cohorts: List[CommonBotCohortConfig] | None = None,
        market_data_provider: Callable[[List[str]], CommonBotMarketTrends] | None = None,
        broadcaster: Callable[[Dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self._news = news
        self._event_store = event_store
        # This round's reactions are cheap deterministic rules: default cohorts
        # do not call the model.  The explicit ``use_llm`` flag and the
        # ``run_commonbot_for_earnings`` LLM path remain available to callers
        # that opt in (and are covered by their own tests).
        self._cohorts = list(cohorts) if cohorts is not None else [
            CommonBotCohortConfig(cohort_id="ret_fast_1", bot_id="commonbot:ret_fast_1", account_id="bot:ret:1", use_llm=False, is_insider=False, rumor_sensitivity=1.35, risk_appetite=1.05, llm_preference=0.35, persona="retail", judgment_mode="follow"),
            CommonBotCohortConfig(cohort_id="ret_fast_2", bot_id="commonbot:ret_fast_2", account_id="bot:ret:2", use_llm=False, is_insider=False, rumor_sensitivity=1.3, risk_appetite=1.0, llm_preference=0.3, persona="retail", judgment_mode="follow"),
            CommonBotCohortConfig(cohort_id="ret_slow_1", bot_id="commonbot:ret_slow_1", account_id="bot:ret:3", use_llm=False, is_insider=False, rumor_sensitivity=1.1, risk_appetite=0.8, llm_preference=0.1, persona="retail", judgment_mode="follow"),
            CommonBotCohortConfig(cohort_id="inst_momentum", bot_id="commonbot:inst_momentum", account_id="bot:inst:1", use_llm=False, is_insider=True, rumor_sensitivity=0.65, risk_appetite=1.15, llm_preference=0.25, persona="institution", judgment_mode="follow"),
            CommonBotCohortConfig(cohort_id="inst_meanrev", bot_id="commonbot:inst_meanrev", account_id="bot:inst:2", use_llm=False, is_insider=True, rumor_sensitivity=0.7, risk_appetite=0.7, llm_preference=0.1, persona="institution", judgment_mode="contrarian"),
            CommonBotCohortConfig(cohort_id="insider_sector", bot_id="commonbot:insider_sector", account_id="bot:inst:3", use_llm=False, is_insider=True, rumor_sensitivity=0.55, risk_appetite=0.9, llm_preference=0.2, persona="institution", judgment_mode="follow"),
        ]
        self._market_data_provider = market_data_provider
        # Legacy immediate path only: one independent slot per trigger.  The
        # timed path keeps each task in news_time_tasks and DEFERs at close,
        # so it never overwrites another pending trigger.
        self._pending_market_open: List[_PendingMarketOpenReaction] = []
        self._intel = NewsIntelligenceEngine()
        self._broadcaster = broadcaster

    # ------------------------------------------------------------------
    # Trigger entry points
    # ------------------------------------------------------------------

    def _remember_pending(self, correlation_id: UUID, reader: ReaderView) -> None:
        key = (str(correlation_id), str(reader.variant_id))
        if any((str(p.correlation_id), str(p.reader.variant_id)) == key for p in self._pending_market_open):
            return
        self._pending_market_open.append(
            _PendingMarketOpenReaction(correlation_id=correlation_id, reader=reader)
        )

    def schedule_broadcast_reactions(
        self,
        *,
        broadcast_event: EventEnvelopeJson,
        now: Optional[datetime] = None,
        force: bool = False,
    ) -> List[Dict[str, Any]]:
        from ifrontier.services import commonbot_scheduled as sched
        return sched.schedule_broadcast_reactions(
            self,
            broadcast_event=broadcast_event,
            now=now,
            force=force,
        )

    def schedule_delivery_reaction(
        self,
        *,
        delivery_event: EventEnvelopeJson,
        now: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        from ifrontier.services import commonbot_scheduled as sched
        return sched.schedule_delivery_reaction(
            self,
            delivery_event=delivery_event,
            now=now,
        )

    def process_scheduled_reaction(
        self,
        *,
        task: Any,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        from ifrontier.services import commonbot_context as ctx

        return ctx.process_scheduled_reaction(self, task, now)

    def maybe_react(
        self,
        *,
        broadcast_event: EventEnvelopeJson,
        force: bool = False,
    ) -> List[EventEnvelopeJson]:
        _log.debug("maybe_react triggered by %s", broadcast_event.event_type)
        if not self._is_news_broadcasted(broadcast_event.event_type):
            return []

        payload = broadcast_event.payload or {}
        channel = str(payload.get("channel") or "")
        # 放宽限制：除了 GLOBAL_MANDATORY，非强制频道也有概率触发（模拟机器人注意力）
        if not force and channel != "GLOBAL_MANDATORY" and random.random() > 0.4:
            return []

        variant_id = str(payload.get("variant_id") or "")
        if not variant_id:
            return []

        reader = self._reader_view(variant_id)
        signal = self._intel.build_reader_signal(
            reader,
            force=force or channel == "GLOBAL_MANDATORY",
        )
        self._intel.ingest(signal)

        emitted: List[EventEnvelopeJson] = []
        corr = broadcast_event.correlation_id or uuid4()

        cfg = load_game_time_config_from_env()
        session = get_market_session(cfg=cfg)
        market_phase = session.phase
        now = economic_now()

        trigger_payload = {
            "event_id": str(broadcast_event.event_id),
            "event_type": str(getattr(broadcast_event.event_type, "value", broadcast_event.event_type)),
            "channel": channel,
            "variant_id": variant_id,
            "correlation_id": str(corr),
        }
        for cohort in self._cohorts:
            recent_news_items = self._recent_news_items(cohort.account_id)
            ctx = self._build_shared_context(
                cohort=cohort,
                variant_id=variant_id,
                news_text=reader.robot_news_text(),
                symbols=list(reader.symbols),
                recent_news_items=recent_news_items,
            )
            if ctx is None:
                continue
            emitted.extend(
                self._execute_cohort_reaction(
                    cohort=cohort,
                    reader=reader,
                    ctx=ctx,
                    variant_id=variant_id,
                    corr=corr,
                    market_phase=market_phase,
                    trigger_kind="broadcast",
                    trigger_payload=trigger_payload,
                    now=now,
                    force=force,
                    allow_guidance=(market_phase == MarketPhase.TRADING),
                    set_pending_on_closed=True,
                )
            )
        return emitted

    def maybe_react_on_market_open(self) -> List[EventEnvelopeJson]:
        cfg = load_game_time_config_from_env()
        session = get_market_session(cfg=cfg)
        if session.phase != MarketPhase.TRADING:
            return []

        pending_list = list(self._pending_market_open)
        if not pending_list:
            return []
        # Drain every independent pending slot exactly once.  The timed path
        # does not use this list; each closed-market task is DEFERred in the
        # queue and re-run at open.
        self._pending_market_open = []
        emitted: List[EventEnvelopeJson] = []
        seen_reactions: set[Tuple[str, str]] = set()
        for pending in pending_list:
            reader = pending.reader
            variant_id = reader.variant_id
            signal = self._intel.build_reader_signal(reader, force=True)
            self._intel.ingest(signal)
            now = economic_now()
            trigger_payload = {
                "event_type": "market.open",
                "variant_id": variant_id,
                "correlation_id": str(pending.correlation_id),
            }
            for cohort in self._cohorts:
                key = (cohort.account_id, variant_id)
                if key in seen_reactions:
                    continue
                seen_reactions.add(key)
                recent_news_items = self._recent_news_items(cohort.account_id)
                ctx = self._build_shared_context(
                    cohort=cohort,
                    variant_id=variant_id,
                    news_text=reader.robot_news_text(),
                    symbols=list(reader.symbols),
                    recent_news_items=recent_news_items,
                )
                if ctx is None:
                    continue
                emitted.extend(
                    self._execute_cohort_reaction(
                        cohort=cohort,
                        reader=reader,
                        ctx=ctx,
                        variant_id=variant_id,
                        corr=pending.correlation_id,
                        market_phase=MarketPhase.TRADING,
                        trigger_kind="market_open",
                        trigger_payload=trigger_payload,
                        now=now,
                        force=True,
                        symbols_limit=1,
                        allow_guidance=True,
                        set_pending_on_closed=False,
                    )
                )
        return emitted

    async def react_to_delivery(
        self,
        *,
        delivery_event: EventEnvelopeJson,
    ) -> List[EventEnvelopeJson]:
        """让机器人响应直接投递给它们的新闻（如 Omen）"""
        payload = delivery_event.payload or {}
        to_player_id = str(payload.get("to_player_id") or "")
        variant_id = str(payload.get("variant_id") or "")

        # 查找该机器人属于哪个 cohort
        target_cohort = next((c for c in self._cohorts if c.account_id == to_player_id), None)
        if not target_cohort or not variant_id:
            return []

        _log.debug("react_to_delivery: Bot %s reacting to news %s", to_player_id, variant_id)

        reader = self._reader_view(variant_id)
        signal = self._intel.build_reader_signal(reader, force=False)
        self._intel.ingest(signal)

        corr = delivery_event.correlation_id or uuid4()
        cfg = load_game_time_config_from_env()
        session = get_market_session(cfg=cfg)
        now = economic_now()
        recent_news_items = self._recent_news_items(to_player_id)

        trigger_payload = {
            "event_id": str(delivery_event.event_id),
            "event_type": str(getattr(delivery_event.event_type, "value", delivery_event.event_type)),
            "variant_id": variant_id,
            "delivery_id": str(payload.get("delivery_id") or ""),
            "to_player_id": to_player_id,
            "from_actor_id": str(payload.get("from_actor_id") or ""),
            "delivery_reason": str(payload.get("delivery_reason") or ""),
            "correlation_id": str(corr),
        }
        ctx = await asyncio.to_thread(
            self._build_shared_context,
            cohort=target_cohort,
            variant_id=variant_id,
            news_text=reader.robot_news_text(),
            symbols=list(reader.symbols),
            recent_news_items=recent_news_items,
        )
        if ctx is None:
            return []
        return await asyncio.to_thread(
            self._execute_cohort_reaction,
            cohort=target_cohort,
            reader=reader,
            ctx=ctx,
            variant_id=variant_id,
            corr=corr,
            market_phase=session.phase,
            trigger_kind="delivery",
            trigger_payload=trigger_payload,
            now=now,
            force=False,
            allow_guidance=(session.phase == MarketPhase.TRADING),
            set_pending_on_closed=False,
        )

    # ------------------------------------------------------------------
    # Guidance / reaction core
    # ------------------------------------------------------------------

    def _resolve_bot_guidance(
        self,
        *,
        cohort: CommonBotCohortConfig,
        variant_id: str,
        account_id: str,
        now: datetime,
        allow_guidance: bool,
    ) -> Dict[str, Any]:
        """Find trusted guidance bound to this exact variant for this bot.

        The guidance is *additional* behaviour: when absent, expired, once-only
        spent or not actually delivered to this account, the ordinary cheap
        news/claim rule still runs.  Only the reserved variant/account pair
        recorded at trusted issue time can match.
        """
        info: Dict[str, Any] = {
            "available": [],
            "matched": None,
            "skipped": [],
            "missed": [],
            "delivery": None,
            "active_count": 0,
        }
        try:
            from ifrontier.services import system_guidance as guidance
        except Exception:
            return info
        try:
            all_issuances = guidance.list_guidance_issuances(variant_id=str(variant_id))
            active = guidance.active_guidance_for_variant(str(variant_id), now=now)
        except Exception:
            return info
        if not all_issuances:
            return info
        persona = _cohort_persona(cohort)
        active_ids = {item["issuance_id"] for item in active}
        delivery = guidance.delivery_observation(str(variant_id), account_id)
        info["delivery"] = delivery
        for issuance in all_issuances:
            try:
                matched = guidance.bot_target_matches(
                    issuance,
                    cohort_id=cohort.cohort_id,
                    bot_id=cohort.bot_id,
                    account_id=account_id,
                    persona=persona,
                )
            except Exception:
                matched = False
            if not matched:
                continue
            info["active_count"] += 1
            target = issuance.get("config") or {}
            entry = {
                "issuance_id": issuance["issuance_id"],
                "guidance_id": issuance["guidance_id"],
                "card_id": issuance["card_id"],
                "variant_id": issuance["variant_id"],
                "decision": target.get("decision") or issuance.get("decision"),
            }
            if issuance["issuance_id"] not in active_ids:
                skipped = {
                    **entry,
                    "reason": "GUIDANCE_EXPIRED",
                    "missed": True,
                    "missed_reason": "GUIDANCE_EXPIRED",
                }
                info["skipped"].append(skipped)
                info["missed"].append(skipped)
                continue
            if not allow_guidance:
                info["skipped"].append({**entry, "reason": "MARKET_NOT_TRADING_DEFERRED"})
                continue
            if delivery is None:
                info["skipped"].append({**entry, "reason": "NOT_DELIVERED_TO_ROLE"})
                continue
            if guidance.guidance_remaining(issuance, account_id) <= 0:
                info["skipped"].append({**entry, "reason": "ONCE_ONLY_ALREADY_USED"})
                continue
            info["available"].append(issuance)
            if info["matched"] is None:
                info["matched"] = issuance
        return info

    def _execute_cohort_reaction(
        self,
        *,
        cohort: CommonBotCohortConfig,
        reader: ReaderView,
        ctx: CommonBotSharedContext,
        variant_id: str,
        corr: UUID,
        market_phase: MarketPhase,
        trigger_kind: str,
        trigger_payload: Dict[str, Any],
        now: datetime,
        force: bool,
        symbols_limit: Optional[int] = None,
        allow_guidance: bool = True,
        set_pending_on_closed: bool = False,
        engine: Optional[NewsIntelligenceEngine] = None,
        conflict_hold: bool = False,
        replace_open_orders: bool = False,
        scheduled_outcome: Optional[Dict[str, Any]] = None,
        scheduled_meta: Optional[Dict[str, Any]] = None,
    ) -> List[EventEnvelopeJson]:
        emitted: List[EventEnvelopeJson] = []
        intel_engine = engine if engine is not None else self._intel
        cancelled_orders: List[Dict[str, Any]] = []
        variant_text = reader.robot_news_text()
        symbols = list(reader.symbols)
        robot_truth_payload = {"kind": reader.kind}
        orders: List[Dict[str, Any]] = []
        fills: List[Dict[str, Any]] = []
        failures: List[Dict[str, Any]] = []
        judgments: List[Dict[str, Any]] = []

        guidance_info = self._resolve_bot_guidance(
            cohort=cohort,
            variant_id=variant_id,
            account_id=cohort.account_id,
            now=now,
            allow_guidance=allow_guidance,
        )
        for skipped in guidance_info.get("skipped") or []:
            failures.append(
                {
                    "code": str(skipped.get("reason") or "GUIDANCE_SKIPPED"),
                    "guidance_id": skipped.get("guidance_id"),
                    "issuance_id": skipped.get("issuance_id"),
                }
            )

        matched = guidance_info.get("matched")
        guided_target: Dict[str, Any] = (matched or {}).get("config") or {}
        guided_decision = str(guided_target.get("decision") or "") if matched else ""
        guided_applied = False

        # Decide which symbols this trigger reads.  Player claims are always
        # judged by the normal rule; guidance can only redirect the cheap
        # behaviour to its authored target symbol(s).
        loop_symbols = list(symbols)
        source_symbol: Optional[str] = symbols[0] if symbols else None
        if matched is not None:
            if guided_decision == "wrong_symbol":
                explicit = str(guided_target.get("target_symbol") or "")
                if explicit:
                    loop_symbols = [explicit]
                    source_symbol = next(
                        (s for s in symbols if s != explicit), symbols[0] if symbols else explicit
                    )
            else:
                explicit = str(guided_target.get("target_symbol") or "")
                if explicit:
                    loop_symbols = [explicit]
                elif guided_target.get("symbols"):
                    loop_symbols = list(guided_target["symbols"])
                source_symbol = loop_symbols[0] if loop_symbols else source_symbol
        if symbols_limit is not None:
            loop_symbols = loop_symbols[: max(0, int(symbols_limit))]

        # Validate a guided target symbol before consuming its once-only slot.
        if matched is not None:
            tradable = True
            try:
                from ifrontier.infra.sqlite.securities import assert_symbol_tradable

                for symbol in loop_symbols:
                    assert_symbol_tradable(symbol)
            except Exception as exc:
                tradable = False
                failures.append(
                    {
                        "code": "GUIDANCE_TARGET_NOT_TRADABLE",
                        "detail": str(exc),
                        "guidance_id": matched.get("guidance_id"),
                        "issuance_id": matched.get("issuance_id"),
                    }
                )
            if not tradable:
                matched = None
                guided_target = {}
                guided_decision = ""
                loop_symbols = list(symbols)
                if symbols_limit is not None:
                    loop_symbols = loop_symbols[: max(0, int(symbols_limit))]
                source_symbol = symbols[0] if symbols else None

        if matched is not None:
            try:
                from ifrontier.services import system_guidance as guidance

                guided_applied = guidance.consume_guidance(
                    matched["issuance_id"], cohort.account_id, now=now
                )
            except Exception:
                guided_applied = False
            if not guided_applied:
                failures.append(
                    {
                        "code": "GUIDANCE_CONSUME_REJECTED",
                        "guidance_id": matched.get("guidance_id"),
                        "issuance_id": matched.get("issuance_id"),
                    }
                )
                matched = None
                guided_target = {}
                guided_decision = ""

        if replace_open_orders:
            # A new material fingerprint is a new decision: replace this
            # account's resting orders on the judged symbols via the real
            # cancel_order path.  Already-executed fills stay untouched.
            from ifrontier.services.commonbot_context import (
                cancel_open_orders_for_symbols,
            )

            cancel_scope = sorted(
                {
                    str(s).upper()
                    for s in list(loop_symbols) + list(symbols)
                    if s
                }
            )
            cancelled_orders = cancel_open_orders_for_symbols(
                cohort.account_id, cancel_scope
            )

        for symbol in loop_symbols:
            signal_symbol = source_symbol if (guided_applied and guided_decision == "wrong_symbol") else symbol
            if engine is not None:
                outlook = intel_engine.symbol_outlook(
                    symbol=signal_symbol or symbol,
                    now=now,
                    rumor_sensitivity=cohort.rumor_sensitivity,
                    risk_appetite=cohort.risk_appetite,
                )
            else:
                outlook = intel_engine.symbol_outlook(
                    symbol=signal_symbol or symbol,
                    rumor_sensitivity=cohort.rumor_sensitivity,
                    risk_appetite=cohort.risk_appetite,
                )
            if guided_applied:
                judgment_mode = "contrarian" if guided_decision == "contrarian" else "follow"
                size_multiplier = float(guided_target.get("size_multiplier") or 1.0)
                use_llm = False
                llm_policy = {"force_level": "NONE", "prefer_llm": False}
            else:
                judgment_mode = cohort.judgment_mode
                size_multiplier = 1.0
                use_llm = cohort.use_llm
                llm_policy = {
                    "force_level": "NONE",
                    "prefer_llm": bool(outlook.conflict >= 0.55 or cohort.llm_preference > 0.22),
                }

            decision_json, trade_json = run_commonbot_for_earnings(
                symbol=symbol,
                visual_truth="UNKNOWN",
                price_series=ctx.trends.symbol_price_series.get(symbol, []),
                bot_id=cohort.bot_id,
                correlation_id=corr,
                news_text=variant_text,
                news_window=ctx.recent_news_items,
                use_llm=use_llm,
                truth_payload=robot_truth_payload,
                is_insider=cohort.is_insider,
                author_id=reader.author_id,
                mutation_depth=reader.mutation_depth,
                strategy_signal={
                    "net_bias": outlook.net_bias,
                    "confidence": outlook.confidence,
                    "urgency": outlook.urgency,
                    "conflict": outlook.conflict,
                    "conflict_hold": bool(conflict_hold and not guided_applied),
                    "conflict_hold_threshold": float(
                        getattr(cohort, "conflict_hold_threshold", 0.55)
                    ),
                    "conflict_hold_bias_floor": float(
                        getattr(cohort, "conflict_hold_bias_floor", 0.18)
                    ),
                },
                llm_policy=llm_policy,
                judgment_mode=judgment_mode,
                size_multiplier=size_multiplier,
            )

            if engine is not None:
                # Timed decisions use the room clock in event metadata; fills
                # are still recorded by the matching engine at execution time.
                try:
                    decision_json = decision_json.model_copy(
                        update={
                            "occurred_at": now,
                            "payload": {
                                **dict(decision_json.payload or {}),
                                "decided_at": now.isoformat(),
                            },
                        }
                    )
                    if trade_json is not None:
                        trade_json = trade_json.model_copy(
                            update={
                                "occurred_at": now,
                                "payload": {
                                    **dict(trade_json.payload or {}),
                                    "created_at": now.isoformat(),
                                },
                            }
                        )
                except Exception:
                    pass

            self._event_store.append(decision_json)
            emitted.append(decision_json)
            decision_payload = decision_json.payload or {}
            why: List[str] = [
                f"visible signal net_bias={float(outlook.net_bias):.3f}, "
                f"confidence={float(outlook.confidence):.3f}, conflict={float(outlook.conflict):.3f}"
            ]
            if guided_applied:
                why.append(
                    f"trusted room-scenario guidance {matched.get('guidance_id')}:{guided_decision} "
                    f"applied to card {matched.get('card_id')} / variant {variant_id}"
                )
            else:
                why.append("ordinary cheap rule on visible text/claim and price trend")
            if judgment_mode == "contrarian":
                why.append("contrarian judgment: acts opposite the visible crowd direction")
            if guided_applied and guided_decision == "wrong_symbol":
                why.append(
                    f"wrong-symbol reaction: reads visible signal for {signal_symbol} "
                    f"and trades {symbol}"
                )
            judgment_entry: Dict[str, Any] = {
                "symbol": symbol,
                "signal_symbol": signal_symbol,
                "action": decision_payload.get("action"),
                "confidence": decision_payload.get("confidence"),
                "judgment_mode": judgment_mode,
                "size_multiplier": size_multiplier,
                "strategy_signal": {
                    "net_bias": float(outlook.net_bias),
                    "confidence": float(outlook.confidence),
                    "urgency": float(outlook.urgency),
                    "conflict": float(outlook.conflict),
                },
                "guidance_applied": bool(guided_applied),
                "why": why,
            }
            judgments.append(judgment_entry)

            if market_phase != MarketPhase.TRADING:
                # 休市期间仅产生可观测的决策事件，且记录“开市补决策”状态。
                if set_pending_on_closed:
                    self._remember_pending(corr, reader)
                failures.append(
                    {
                        "code": "MARKET_CLOSED",
                        "symbol": symbol,
                        "detail": f"decision recorded in {market_phase.value}; no order submitted",
                    }
                )
                continue

            if trade_json is not None:
                self._event_store.append(trade_json)
                emitted.append(trade_json)
                result = self._submit_trade_from_intent(
                    account_id=cohort.account_id,
                    symbol=symbol,
                    trade_payload=trade_json.payload,
                    urgency=outlook.urgency,
                    conflict=outlook.conflict,
                    log_prefix=trigger_kind,
                    enforce_account_bounds=True,
                ) or {}
                orders.extend(result.get("orders") or [])
                fills.extend(result.get("fills") or [])
                failures.extend(result.get("failures") or [])
                if scheduled_outcome is not None:
                    scheduled_outcome.setdefault("fill_events", []).extend(
                        result.get("fill_events") or []
                    )

        actions = [j.get("action") for j in judgments]
        if fills:
            outcome = "FILLED"
        elif orders:
            outcome = "ORDERED"
        elif any(a in {"BUY", "SELL"} for a in actions):
            outcome = "SKIPPED_OR_ATTEMPT_FAILED"
        else:
            outcome = "HOLD"

        self._record_trader_trace(
            cohort=cohort,
            reader=reader,
            ctx=ctx,
            variant_id=variant_id,
            trigger_kind=trigger_kind,
            trigger_payload=trigger_payload,
            market_phase=market_phase,
            force=force,
            now=now,
            guidance_info=guidance_info,
            guided_applied=guided_applied,
            judged=judgments,
            orders=orders,
            fills=fills,
            failures=failures,
            outcome=outcome,
            cancelled_orders=cancelled_orders,
            scheduled_meta=scheduled_meta,
        )
        if scheduled_outcome is not None:
            scheduled_outcome["cancelled_orders"] = list(cancelled_orders)
            scheduled_outcome["order_ids"] = [
                str(o.get("order_id")) for o in orders if o.get("order_id")
            ]
            scheduled_outcome["fills"] = list(fills)
            scheduled_outcome["judged"] = list(judgments)
            scheduled_outcome["guidance_info"] = guidance_info
            scheduled_outcome["guided_applied"] = bool(guided_applied)
            scheduled_outcome["outcome"] = outcome
        return emitted

    def _record_trader_trace(
        self,
        *,
        cohort: CommonBotCohortConfig,
        reader: ReaderView,
        ctx: CommonBotSharedContext,
        variant_id: str,
        trigger_kind: str,
        trigger_payload: Dict[str, Any],
        market_phase: MarketPhase,
        force: bool,
        now: datetime,
        guidance_info: Dict[str, Any],
        guided_applied: bool,
        judged: List[Dict[str, Any]],
        orders: List[Dict[str, Any]],
        fills: List[Dict[str, Any]],
        failures: List[Dict[str, Any]],
        outcome: str,
        cancelled_orders: Optional[List[Dict[str, Any]]] = None,
        scheduled_meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        from ifrontier.services import commonbot_scheduled as sched
        sched.record_trader_trace(
            self,
            cohort=cohort,
            reader=reader,
            ctx=ctx,
            variant_id=variant_id,
            trigger_kind=trigger_kind,
            trigger_payload=trigger_payload,
            market_phase=market_phase,
            force=force,
            now=now,
            guidance_info=guidance_info,
            guided_applied=guided_applied,
            judged=judged,
            orders=orders,
            fills=fills,
            failures=failures,
            outcome=outcome,
            cancelled_orders=cancelled_orders,
            scheduled_meta=scheduled_meta,
        )

    # ------------------------------------------------------------------
    # Context / reader helpers (reader-only; hidden truth never enters)
    # ------------------------------------------------------------------

    def _recent_news_items(self, account_id: str) -> List[Dict[str, Any]]:
        try:
            inbox = self._news.list_inbox(player_id=account_id, limit=5)
            return [
                {"text": item["text"], "delivered_at": item["created_at"]}
                for item in inbox
            ]
        except Exception:
            return []

    def _build_shared_context(
        self,
        *,
        cohort: CommonBotCohortConfig,
        variant_id: str,
        news_text: str,
        symbols: List[str],
        recent_news_items: List[Dict[str, Any]] | None = None,
    ) -> CommonBotSharedContext | None:
        try:
            snap = load_account_snapshot(cohort.account_id)
        except ValueError:
            return None

        recent_variant_ids = [variant_id]
        recent_news_texts = [news_text] if news_text else []

        trends = CommonBotMarketTrends()
        if self._market_data_provider is not None:
            trends = self._market_data_provider(symbols)
        else:
            cfg = load_game_time_config_from_env()
            session = get_market_session(cfg=cfg)
            trends.market_phase = session.phase.value
            for s in symbols:
                q = get_quote(s)
                trends.market_quotes[s] = {
                    "symbol": q.symbol,
                    "last_price": q.last_price,
                    "prev_price": q.prev_price,
                    "change_pct": q.change_pct,
                    "ma_5": q.ma_5,
                    "ma_20": q.ma_20,
                    "vol_20": q.vol_20,
                }
                trends.symbol_price_series[s] = get_price_series(symbol=s, limit=200)

        return build_context_from_account_snapshot(
            cohort_id=cohort.cohort_id,
            account_snapshot=snap,
            recent_news_texts=recent_news_texts[: cohort.max_news_items],
            recent_variant_ids=recent_variant_ids[: cohort.max_news_items],
            recent_news_items=recent_news_items,
            trends=trends,
        )

    def _load_variant_context(self, variant_id: str) -> Dict[str, Any]:
        rec = self._news.get_variant_context(variant_id=variant_id)
        return rec or {}

    def _reader_view(self, variant_id: str) -> ReaderView:
        """Build the reader-visible view (never hidden truth) for a version."""
        ctx = self._load_variant_context(variant_id)
        view = build_reader_view(variant_id=variant_id, ctx=ctx)
        if not view.symbols:
            # v0.1: cards without explicit symbols still reach the default
            # watchlist; symbols are visible card metadata, not hidden truth.
            source = dict(ctx or {})
            source["symbols"] = list(_DEFAULT_SYMBOLS)
            view = build_reader_view(variant_id=variant_id, ctx=source)
            _log.debug("News %s has no symbols, using defaults: %s", variant_id, list(_DEFAULT_SYMBOLS))
        return view

    # ------------------------------------------------------------------
    # Order execution (bounded by actual cash / position; real matching)
    # ------------------------------------------------------------------

    @staticmethod
    def _is_news_broadcasted(event_type: str) -> bool:
        et = getattr(event_type, "value", event_type)
        return str(et) in {
            str(EventType.NEWS_BROADCASTED),
            EventType.NEWS_BROADCASTED.value,
        }

    def _submit_trade_from_intent(
        self,
        *,
        account_id: str,
        symbol: str,
        trade_payload: Dict[str, Any],
        urgency: float,
        conflict: float,
        log_prefix: str,
        enforce_account_bounds: bool = False,
    ) -> Dict[str, Any]:
        side = str(trade_payload.get("side") or "").upper()
        result: Dict[str, Any] = {
            "account_id": account_id,
            "symbol": symbol,
            "side": side,
            "order_type": None,
            "order_id": None,
            "requested_size": None,
            "submitted_size": 0.0,
            "price": None,
            "orders": [],
            "fills": [],
            "fill_events": [],
            "failures": [],
        }
        if side not in {"BUY", "SELL"}:
            result["failures"].append({"code": "INVALID_SIDE", "detail": str(side)})
            return result

        last_price_val = trade_payload.get("price_hint")
        if last_price_val is None:
            from ifrontier.infra.sqlite.market import get_last_price

            last_price = get_last_price(symbol) or 0.0
        else:
            last_price = float(last_price_val)

        if last_price <= 0:
            _log.debug("%s: Skipping trade for %s: invalid price %s", log_prefix, symbol, last_price)
            result["failures"].append(
                {"code": "PRICE_UNAVAILABLE", "detail": f"last price {last_price}"}
            )
            return result

        size = float(trade_payload.get("size") or 1.0)
        result["requested_size"] = size
        confidence = float(trade_payload.get("confidence") or 0.5)
        urgency = max(0.0, min(1.0, float(urgency)))
        conflict = max(0.0, min(1.0, float(conflict)))

        # 急切度越高越倾向市价；冲突越高越保守
        use_market_order = urgency >= 0.75 and conflict <= 0.65
        result["order_type"] = "MARKET" if use_market_order else "LIMIT"

        offset = 0.004 + (0.028 * confidence) + (0.018 * urgency)
        offset *= max(0.5, 1.0 - 0.45 * conflict)
        order_price = last_price * (1.0 + offset if side == "BUY" else 1.0 - offset)
        reference_price = last_price if use_market_order else order_price

        # Bounded by the account's actual cash / position before any order is
        # sent.  The matching engine / ledger still enforce the same limits.
        if enforce_account_bounds:
            try:
                snap = load_account_snapshot(account_id)
            except ValueError:
                snap = None
            if snap is None:
                result["failures"].append(
                    {"code": "ACCOUNT_NOT_FOUND", "detail": account_id}
                )
                return result
            if side == "BUY":
                cash = max(0.0, float(snap.cash))
                affordable = cash / reference_price if reference_price > 0 else 0.0
                if affordable < 0.01:
                    result["failures"].append(
                        {
                            "code": "INSUFFICIENT_CASH",
                            "available_cash": cash,
                            "reference_price": reference_price,
                        }
                    )
                    return result
                if size > affordable:
                    bounded = affordable * 0.999999
                    result["failures"].append(
                        {
                            "code": "SIZE_CLAMPED_BY_CASH",
                            "requested_size": size,
                            "bounded_size": bounded,
                            "available_cash": cash,
                            "reference_price": reference_price,
                        }
                    )
                    size = bounded
            else:
                positions = dict(snap.positions or {})
                available = float(positions.get(symbol.upper(), positions.get(symbol, 0.0)) or 0.0)
                if available < 0.01:
                    result["failures"].append(
                        {
                            "code": "NO_POSITION",
                            "available_position": available,
                        }
                    )
                    return result
                if size > available:
                    result["failures"].append(
                        {
                            "code": "SIZE_CLAMPED_BY_POSITION",
                            "requested_size": size,
                            "bounded_size": available,
                            "available_position": available,
                        }
                    )
                    size = available
            if size < 0.01:
                result["failures"].append(
                    {"code": "SIZE_TOO_SMALL", "bounded_size": size}
                )
                return result

        result["submitted_size"] = float(size)
        try:
            if use_market_order:
                _log.debug(
                    "%s: %s submitting MARKET %s %s qty=%.2f (urgency=%.2f, conflict=%.2f)",
                    log_prefix, account_id, side, symbol, size, urgency, conflict,
                )
                order_id = None
                order_price_out: Optional[float] = None
                matches = submit_market_order(
                    account_id=account_id,
                    symbol=symbol,
                    side=side,
                    quantity=size,
                )
            else:
                order_price_out = float(order_price)
                _log.debug(
                    "%s: %s submitting LIMIT %s %s px=%.2f qty=%.2f (offset=%.4f, conf=%.2f)",
                    log_prefix, account_id, side, symbol, order_price, size, offset, confidence,
                )
                order_id, matches = submit_limit_order(
                    account_id=account_id,
                    symbol=symbol,
                    side=side,
                    price=float(order_price),
                    quantity=size,
                )
            result["order_id"] = order_id
            result["price"] = order_price_out
            order_entry = {
                "order_id": order_id,
                "symbol": symbol,
                "side": side,
                "order_type": result["order_type"],
                "price": order_price_out,
                "quantity": float(size),
                "status": "SUBMITTED",
            }
            result["orders"].append(order_entry)

            for m in matches:
                try:
                    ev = m.executed_event.model_dump()
                except Exception:
                    ev = {}
                if not isinstance(ev, dict):
                    ev = {}
                payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else ev
                fill = {
                    "event_id": str(ev.get("event_id") or ""),
                    "symbol": str(payload.get("symbol") or symbol),
                    "price": float(payload.get("price") or 0.0),
                    "quantity": float(payload.get("quantity") or 0.0),
                    "buy_account_id": payload.get("buy_account_id"),
                    "sell_account_id": payload.get("sell_account_id"),
                    "order_type": payload.get("order_type") or result["order_type"],
                }
                result["fills"].append(fill)
                if isinstance(ev, dict) and ev:
                    result["fill_events"].append(dict(ev))
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop is not None:
                    loop.create_task(self._broadcast_event(ev))
                else:
                    asyncio.run(self._broadcast_event(ev))

            filled = sum(item["quantity"] for item in result["fills"])
            order_entry["filled_quantity"] = filled
            if result["order_type"] == "MARKET":
                if not result["fills"]:
                    order_entry["status"] = "UNFILLED"
                    result["failures"].append(
                        {
                            "code": "NO_LIQUIDITY",
                            "detail": "market order found no resting counterparty",
                        }
                    )
                elif filled + 1e-9 < size:
                    order_entry["status"] = "PARTIAL_FILLED"
                    result["failures"].append(
                        {
                            "code": "PARTIAL_LIQUIDITY",
                            "requested_size": float(size),
                            "filled_size": filled,
                        }
                    )
                else:
                    order_entry["status"] = "FILLED"
            else:
                if not result["fills"]:
                    order_entry["status"] = "OPEN"
                    order_entry["liquidity"] = "NO_IMMEDIATE_COUNTERPARTY"
                elif filled + 1e-9 < size:
                    order_entry["status"] = "PARTIAL_FILLED"
                    order_entry["liquidity"] = "PARTIAL_LIQUIDITY"
                else:
                    order_entry["status"] = "FILLED"
        except Exception as exc:
            _log.warning("%s: Order failed for %s: %s", log_prefix, account_id, exc)
            result["failures"].append({"code": "ORDER_REJECTED", "detail": str(exc)})
        return result

    async def _broadcast_event(self, ev: Dict[str, Any]) -> None:
        """使用 broadcaster 回调或回退到 hub 直接广播。"""
        if self._broadcaster:
            await self._broadcaster(ev)
            return
        # 回退：直接调用 hub（保持向后兼容）
        from ifrontier.app.ws import hub
        chs = ["events"]
        ev_type = ev.get("event_type")
        if ev_type:
            chs.append(str(ev_type))
        await hub.broadcast_many(chs, ev)

    @staticmethod
    def _broadcast_event_sync(channel: str, payload: Dict[str, Any]) -> None:
        """同步兼容方法，仅在不使用 broadcaster 时使用。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            from ifrontier.app.ws import hub
            asyncio.run(hub.broadcast_many([channel], payload))
            return
        from ifrontier.app.ws import hub
        loop.create_task(hub.broadcast_many([channel], payload))
