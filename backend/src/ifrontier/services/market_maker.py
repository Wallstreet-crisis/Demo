from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from ifrontier.infra.sqlite.ledger import create_account, get_snapshot
from ifrontier.infra.sqlite.market import get_last_price, get_price_series, list_trades
from ifrontier.infra.sqlite.securities import list_securities, SecuritySpec
from ifrontier.services.matching import submit_limit_order, MatchResult
from ifrontier.core.ai_logger import log_ai_action
from ifrontier.core.logger import get_logger
from ifrontier.services.flow_detector import FlowDetector
from ifrontier.services.game_time import economic_now

_log = get_logger(__name__)


@dataclass(frozen=True)
class MarketMakerConfig:
    account_id: str
    spread_pct: float
    min_qty: float


# ── 做市商资本池基准 ──
BASELINE_CAPITAL = 1_000_000_000.0
DAILY_REGEN_CAP = 0.6

# ── 广播事件阈值（与模式阈值独立，用于 scheduler 事件广播）──
HEALTH_WARN_THRESHOLD = 0.3
HEALTH_CRITICAL_THRESHOLD = 0.1

# ── 仓位硬约束 ──
MAX_POSITION_PCT = 0.25
MIN_CASH_RESERVE = 0.05
MAX_SYMBOLS_SIMULTANEOUS = 5
QUOTE_PCT = 0.005  # 每单占目标仓位的比例

# ── 健康度阈值 ──
HEALTH_NORMAL_THRESHOLD = 0.5
HEALTH_YELLOW_THRESHOLD = 0.2
HEALTH_RED_THRESHOLD = 0.1
HEALTH_DEAD_THRESHOLD = 0.01

# ── 指引效果硬上限（任何卡片配置都不能突破）──
MAX_GUIDED_SPREAD_MULTIPLIER = 5.0
MAX_GUIDED_SIZE_MULTIPLIER = 5.0
MIN_GUIDED_SIZE_MULTIPLIER = 0.05
MAX_EFFECTIVE_SPREAD = 0.20


class MarketMakerMode(Enum):
    NORMAL = "normal"
    YELLOW = "yellow"
    RED = "red"
    PAUSED = "paused"


def _determine_mode(health: float) -> MarketMakerMode:
    if health < HEALTH_DEAD_THRESHOLD:
        return MarketMakerMode.PAUSED
    if health < HEALTH_RED_THRESHOLD:
        return MarketMakerMode.PAUSED
    if health < HEALTH_YELLOW_THRESHOLD:
        return MarketMakerMode.RED
    if health < HEALTH_NORMAL_THRESHOLD:
        return MarketMakerMode.YELLOW
    return MarketMakerMode.NORMAL


def _vwap(trades) -> float:
    if not trades:
        return 0.0
    total_value = sum(t.price * t.quantity for t in trades)
    total_qty = sum(t.quantity for t in trades)
    if total_qty <= 0:
        return trades[-1].price
    return total_value / total_qty


def _inventory_skew(current_position: float, target_position: float) -> float:
    if target_position <= 0:
        return 0.0
    deviation = (current_position - target_position) / target_position
    return -math.tanh(deviation * 2.0)


def _regen_rate(health: float) -> float:
    if health < 0.1:
        return 0.0
    if health < 0.3:
        return 0.02
    if health < 0.6:
        return 0.01
    return 0.005


def _parse_iso(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _visible_variant(variant_id: str) -> Dict[str, Any]:
    """Read only reader-visible columns of a variant (never truth/risk/plot)."""
    try:
        from ifrontier.infra.sqlite.db import get_connection

        conn = get_connection()
        row = conn.execute(
            "SELECT variant_id, card_id, kind, text, author_id, mutation_depth, published_at "
            "FROM news WHERE variant_id = ? LIMIT 1",
            (str(variant_id),),
        ).fetchone()
    except Exception:
        return {}
    if row is None:
        return {}
    return {
        "variant_id": str(row["variant_id"] or ""),
        "card_id": str(row["card_id"] or ""),
        "kind": str(row["kind"] or ""),
        "text": str(row["text"] or ""),
        "author_id": str(row["author_id"] or ""),
        "mutation_depth": int(row["mutation_depth"] or 0),
        "published_at": str(row["published_at"] or ""),
    }


class MarketMaker:
    def __init__(self, *, cfg: MarketMakerConfig) -> None:
        self._cfg = cfg
        self._last_health: float = 1.0
        self._bankrupt_announced: bool = False
        self._flow_detector = FlowDetector()

    # ------------------------------------------------------------------
    # Health / capital (unchanged economics)
    # ------------------------------------------------------------------

    def compute_health(self) -> float:
        snap = get_snapshot(self._cfg.account_id)
        cash = float(snap.cash)

        position_value = 0.0
        for sec in list_securities(status="TRADABLE"):
            qty = float(snap.positions.get(sec.symbol.upper(), 0.0))
            if qty > 0:
                price = get_last_price(sec.symbol) or float(sec.seed_price)
                position_value += qty * price

        total = cash + position_value
        health = total / BASELINE_CAPITAL if BASELINE_CAPITAL > 0 else 0.0
        return max(0.0, health)

    def daily_regen(self) -> None:
        from ifrontier.infra.sqlite.db import get_connection

        health = self.compute_health()
        if health >= DAILY_REGEN_CAP:
            return

        rate = _regen_rate(health)
        if rate <= 0:
            return

        regen_cash = BASELINE_CAPITAL * rate * 0.5
        regen_qty_budget = BASELINE_CAPITAL * rate * 0.5

        conn = get_connection()
        with conn:
            conn.execute(
                "UPDATE accounts SET cash = cash + ? WHERE account_id = ?",
                (regen_cash, self._cfg.account_id),
            )
            securities = list_securities(status="TRADABLE")
            if securities:
                per_symbol_budget = regen_qty_budget / len(securities)
                for sec in securities:
                    price = get_last_price(sec.symbol) or float(sec.seed_price)
                    if price > 0:
                        regen_qty = per_symbol_budget / price
                        conn.execute(
                            "UPDATE positions SET quantity = quantity + ? "
                            "WHERE account_id = ? AND symbol = ?",
                            (regen_qty, self._cfg.account_id, sec.symbol),
                        )

        self._bankrupt_announced = False
        log_ai_action(
            agent_id=self._cfg.account_id,
            action_type="MM_REGEN",
            detail=f"Daily regen applied. Cash +{regen_cash:,.0f}, Health before: {health:.2%}, Rate: {rate:.2%}"
        )

    def _mode_params(self, mode: MarketMakerMode) -> tuple:
        if mode == MarketMakerMode.NORMAL:
            return (0.005, 0.01, 1.0, 7)
        if mode == MarketMakerMode.YELLOW:
            return (0.01, 0.015, 0.5, 5)
        if mode == MarketMakerMode.RED:
            return (0.015, 0.02, 0.2, 3)
        return (0.0, 0.0, 0.0, 0)

    def _fair_value(self, symbol: str, seed_price: float) -> float:
        short_limit = 20
        long_limit = 100

        short_trades = list_trades(symbol=symbol, limit=short_limit)
        long_trades = list_trades(symbol=symbol, limit=long_limit)

        short_vwap = _vwap(short_trades) if short_trades else seed_price
        long_vwap = _vwap(long_trades) if len(long_trades) >= long_limit else seed_price

        prices = get_price_series(symbol=symbol, limit=30)
        if len(prices) >= 5:
            mean = sum(prices) / len(prices)
            cv = (max(prices) - min(prices)) / mean if mean > 0 else 0
            market_is_calm = cv < 0.10
        else:
            market_is_calm = True

        if market_is_calm:
            return short_vwap * 0.5 + long_vwap * 0.3 + seed_price * 0.2
        return seed_price * 0.4 + long_vwap * 0.4 + short_vwap * 0.2

    def _volume_ranked_symbols(self) -> List[str]:
        from ifrontier.infra.sqlite.db import get_connection
        conn = get_connection()
        rows = conn.execute(
            "SELECT symbol, SUM(quantity) AS vol FROM market_trades GROUP BY symbol ORDER BY vol DESC"
        ).fetchall()
        return [str(r["symbol"]) for r in rows]

    def _select_active_symbols(self, mode: MarketMakerMode) -> List[SecuritySpec]:
        all_tradable = list_securities(status="TRADABLE")
        if not all_tradable:
            return []

        _, _, _, max_symbols = self._mode_params(mode)
        if max_symbols >= len(all_tradable):
            return all_tradable

        volume_ranking = self._volume_ranked_symbols()
        symbol_rank = {sym: i for i, sym in enumerate(volume_ranking)}
        sorted_tradable = sorted(all_tradable, key=lambda s: symbol_rank.get(s.symbol, 999))
        return sorted_tradable[:max_symbols]

    # ------------------------------------------------------------------
    # Guidance: bind trusted room-scenario cards to real quotes
    # ------------------------------------------------------------------

    def _resolve_mm_guidance(self, *, now: datetime) -> Dict[str, Any]:
        """Find active market-maker guidance observed by this account.

        Observation must be real: a public broadcast of the exact runtime
        variant, or an actual delivery to the market-maker account for a
        ``private`` audience step.  Expired/consumed issuances are reported as
        skipped so an explanation trace can say why nothing changed.
        """
        info: Dict[str, Any] = {"available": [], "skipped": [], "all": []}
        try:
            from ifrontier.services import system_guidance as guidance
        except Exception:
            return info
        try:
            issuances = guidance.list_guidance_issuances(role=guidance.ROLE_MM)
        except Exception:
            return info
        for issuance in issuances:
            try:
                if not guidance.mm_target_matches(issuance, account_id=self._cfg.account_id):
                    continue
            except Exception:
                continue
            info["all"].append(issuance)
            target = issuance.get("config") or {}
            entry = {
                "issuance_id": issuance["issuance_id"],
                "guidance_id": issuance["guidance_id"],
                "card_id": issuance["card_id"],
                "variant_id": issuance["variant_id"],
                "decision": target.get("decision") or issuance.get("decision"),
                "expires_at": issuance.get("expires_at"),
            }
            availability = guidance.mm_guidance_availability(
                issuance, account_id=self._cfg.account_id, now=now
            )
            if not availability.get("available"):
                skipped = {
                    **entry,
                    "reason": availability.get("reason") or "GUIDANCE_NOT_AVAILABLE",
                    "missed": bool(availability.get("missed")),
                }
                if availability.get("missed_reason"):
                    skipped["missed_reason"] = availability.get("missed_reason")
                if availability.get("observation_at"):
                    skipped["observation_at"] = availability.get("observation_at")
                if availability.get("effective_at"):
                    skipped["effective_at"] = availability.get("effective_at")
                if availability.get("delay_seconds") is not None:
                    skipped["delay_seconds"] = availability.get("delay_seconds")
                if availability.get("remaining_seconds") is not None:
                    skipped["remaining_seconds"] = availability.get("remaining_seconds")
                info["skipped"].append(skipped)
                if availability.get("missed"):
                    info.setdefault("missed", []).append(skipped)
                continue
            observation = availability["observation"]
            try:
                described = guidance.describe_issuance(issuance, self._cfg.account_id)
            except Exception:
                described = {}
            info["available"].append(
                {
                    "issuance": issuance,
                    "target": target,
                    "observation": observation,
                    "observation_kind": availability.get("observation_kind"),
                    "observation_at": availability.get("observation_at"),
                    "actionable_at": availability.get("effective_at"),
                    "delay_seconds": availability.get("delay_seconds"),
                    "description": described,
                }
            )
        return info

    def _consume_mm_guidance(self, item: Dict[str, Any], now: datetime) -> bool:
        try:
            from ifrontier.services import system_guidance as guidance

            return bool(
                guidance.consume_guidance(
                    item["issuance"]["issuance_id"], self._cfg.account_id, now=now
                )
            )
        except Exception:
            _log.exception("Failed to consume market-maker guidance")
            return False

    @staticmethod
    def _resolve_focus_symbols(
        target: Dict[str, Any], tradable: List[SecuritySpec]
    ) -> set[str]:
        focus = {str(s).upper() for s in (target.get("focus_symbols") or [])}
        sector = str(target.get("focus_sector") or "").strip().upper()
        if sector:
            focus.update(
                str(sec.symbol).upper()
                for sec in tradable
                if str(sec.sector or "").strip().upper() == sector
            )
        return focus

    # ------------------------------------------------------------------
    # Tick
    # ------------------------------------------------------------------

    def tick_once(
        self,
        *,
        active_chains_count: int = 0,
        now: Optional[datetime] = None,
        record_trace: bool = False,
    ) -> List[MatchResult]:
        now_dt = economic_now() if now is None else now
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        create_account(self._cfg.account_id, owner_type="market_maker", initial_cash=0.0)

        from ifrontier.infra.sqlite.orders import cancel_orders_by_account
        cancel_orders_by_account(self._cfg.account_id)

        health = self.compute_health()
        self._last_health = health

        mode = _determine_mode(health)
        guidance_info = self._resolve_mm_guidance(now=now_dt)
        available_guidance = list(guidance_info.get("available") or [])

        if mode == MarketMakerMode.PAUSED:
            if not self._bankrupt_announced:
                log_ai_action(
                    agent_id=self._cfg.account_id,
                    action_type="MM_BANKRUPT",
                    detail=f"Market maker is bankrupt! Health: {health:.4%}. Halting all market making."
                )
                self._bankrupt_announced = True
            failures = [
                {
                    "code": "MM_PAUSED",
                    "detail": f"health {health:.4%} below quoting threshold",
                }
            ]
            for skipped in guidance_info.get("skipped") or []:
                failures.append({"code": skipped["reason"], **skipped})
            if record_trace or available_guidance:
                self._record_mm_trace(
                    now=now_dt,
                    health=health,
                    mode=mode,
                    base_spread=None,
                    effective_spread=None,
                    active_chains_count=active_chains_count,
                    guidance_info=guidance_info,
                    applied_guidance=[],
                    quotes=[],
                    orders=[],
                    fills=[],
                    failures=failures,
                    outcome="PAUSED",
                    noticed=False,
                )
            return []

        snap = get_snapshot(self._cfg.account_id)
        total_capital = float(snap.cash) + sum(
            float(snap.positions.get(sec.symbol.upper(), 0.0)) * (
                get_last_price(sec.symbol) or float(sec.seed_price)
            )
            for sec in list_securities(status="TRADABLE")
        )

        min_spread, max_spread, qty_mult, _ = self._mode_params(mode)
        base_spread = min_spread + (max_spread - min_spread) * (1.0 - health)

        all_tradable = list_securities(status="TRADABLE")
        active_symbols = self._select_active_symbols(mode)
        symbol_count = len(active_symbols)
        target_value_per_symbol = total_capital * (0.15 / max(symbol_count, 1))

        min_cash_reserve = total_capital * MIN_CASH_RESERVE
        max_position_per_symbol = total_capital * MAX_POSITION_PCT

        attack_side = self._flow_detector.attack_side()
        failures: List[Dict[str, Any]] = []
        for skipped in guidance_info.get("skipped") or []:
            failures.append({"code": skipped["reason"], **skipped})

        # 1) Apply guidance that narrows the universe (focus) or widens quotes.
        #    Each consumed issuance spends one bounded round; the consumption
        #    happens only when the guidance actually scopes at least one active
        #    symbol, and only while the exact variant was observed + unexpired.
        applied_guidance: List[Dict[str, Any]] = []
        for item in available_guidance:
            target = item["target"]
            decision = str(target.get("decision") or "")
            entry = {
                "issuance_id": item["issuance"]["issuance_id"],
                "guidance_id": item["issuance"]["guidance_id"],
                "decision": decision,
                "note": target.get("note") or "",
                "card_id": item["issuance"]["card_id"],
                "variant_id": item["issuance"]["variant_id"],
                "observation_kind": (item.get("observation") or {}).get("kind"),
                "observation_at": item.get("observation_at"),
                "actionable_at": item.get("actionable_at"),
                "delay_seconds": item.get("delay_seconds"),
                "spread_multiplier": float(target.get("spread_multiplier") or 1.0),
                "size_multiplier": float(target.get("size_multiplier") or 1.0),
                "symbols": None,
            }
            if decision == "focus":
                focus_set = self._resolve_focus_symbols(target, all_tradable)
                matching = [s for s in active_symbols if s.symbol.upper() in focus_set]
                if not focus_set or not matching:
                    failures.append(
                        {
                            "code": "GUIDANCE_FOCUS_NO_MATCHING_SYMBOLS",
                            **entry,
                            "focus_symbols": sorted(focus_set),
                        }
                    )
                    continue
                if not self._consume_mm_guidance(item, now_dt):
                    failures.append({"code": "GUIDANCE_CONSUME_REJECTED", **entry})
                    continue
                entry["focus_symbols_resolved"] = sorted(focus_set)
                active_symbols = matching
                applied_guidance.append(entry)
            elif decision == "widen_spread":
                scope = {str(s).upper() for s in (target.get("symbols") or [])}
                matching = [
                    s for s in active_symbols
                    if not scope or s.symbol.upper() in scope
                ]
                if not matching:
                    failures.append(
                        {
                            "code": "GUIDANCE_NO_MATCHING_SYMBOLS",
                            **entry,
                            "symbols": sorted(scope),
                        }
                    )
                    continue
                if not self._consume_mm_guidance(item, now_dt):
                    failures.append({"code": "GUIDANCE_CONSUME_REJECTED", **entry})
                    continue
                entry["symbols"] = sorted(scope) if scope else None
                applied_guidance.append(entry)
            else:
                failures.append(
                    {"code": "UNSUPPORTED_GUIDANCE_DECISION", **entry}
                )

        if not active_symbols:
            log_ai_action(
                agent_id=self._cfg.account_id,
                action_type="MM_TICK",
                detail=(
                    f"Mode: {mode.value} | Health: {health:.2%} | "
                    f"Spread: {base_spread:.2%} | ActiveSymbols: 0/{len(all_tradable)} | "
                    "Guidance left no quotable symbol"
                ),
            )
            guidance_attempt_failed = bool(guidance_info.get("available")) and not applied_guidance
            if record_trace or applied_guidance or guidance_attempt_failed:
                self._record_mm_trace(
                    now=now_dt,
                    health=health,
                    mode=mode,
                    base_spread=base_spread,
                    effective_spread=base_spread,
                    active_chains_count=active_chains_count,
                    guidance_info=guidance_info,
                    applied_guidance=applied_guidance,
                    quotes=[],
                    orders=[],
                    fills=[],
                    failures=failures,
                    outcome="NO_QUOTES",
                    noticed=bool(applied_guidance),
                )
            return []

        log_ai_action(
            agent_id=self._cfg.account_id,
            action_type="MM_TICK",
            detail=(
                f"Mode: {mode.value} | Health: {health:.2%} | "
                f"Spread: {base_spread:.2%} | QtyMult: {qty_mult:.2f} | "
                f"ActiveSymbols: {len(active_symbols)}/{len(all_tradable)} | "
                f"Guidance: {len(applied_guidance)} | AttackSide: {attack_side or 'none'}"
            )
        )

        quotes: List[Dict[str, Any]] = []
        orders: List[Dict[str, Any]] = []
        fills: List[Dict[str, Any]] = []
        all_matches: List[MatchResult] = []

        for sec in active_symbols:
            symbol_upper = sec.symbol.upper()
            seed_price = float(sec.seed_price)
            fair = self._fair_value(sec.symbol, seed_price)
            if fair <= 0:
                failures.append(
                    {"code": "FAIR_VALUE_UNAVAILABLE", "symbol": sec.symbol}
                )
                continue

            # Guidance multipliers for this symbol (product across targets, hard capped).
            spread_mult = 1.0
            size_mult = 1.0
            guidance_ids: List[str] = []
            for entry in applied_guidance:
                if entry["decision"] == "widen_spread":
                    scope = set(entry.get("symbols") or [])
                    if scope and symbol_upper not in scope:
                        continue
                    spread_mult *= float(entry.get("spread_multiplier") or 1.0)
                    size_mult *= float(entry.get("size_multiplier") or 1.0)
                    guidance_ids.append(entry["issuance_id"])
                elif entry["decision"] == "focus":
                    if symbol_upper not in set(entry.get("focus_symbols_resolved") or []):
                        continue
                    spread_mult *= float(entry.get("spread_multiplier") or 1.0)
                    size_mult *= float(entry.get("size_multiplier") or 1.0)
                    guidance_ids.append(entry["issuance_id"])
            spread_mult = max(1.0, min(MAX_GUIDED_SPREAD_MULTIPLIER, spread_mult))
            size_mult = max(
                MIN_GUIDED_SIZE_MULTIPLIER, min(MAX_GUIDED_SIZE_MULTIPLIER, size_mult)
            )
            effective_spread = min(MAX_EFFECTIVE_SPREAD, base_spread * spread_mult)

            current_pos = float(snap.positions.get(symbol_upper, 0.0))
            target_pos = target_value_per_symbol / fair
            raw_skew = _inventory_skew(current_pos, target_pos)
            skew = raw_skew * effective_spread

            bid_price = fair * (1.0 - effective_spread / 2.0 + skew)
            ask_price = fair * (1.0 + effective_spread / 2.0 + skew)
            base_qty = max(target_pos * QUOTE_PCT * qty_mult, float(self._cfg.min_qty))
            qty = max(base_qty * size_mult, float(self._cfg.min_qty))

            quote_record = {
                "symbol": sec.symbol,
                "fair": round(fair, 8),
                "seed_price": seed_price,
                "base_spread": round(base_spread, 8),
                "effective_spread": round(effective_spread, 8),
                "spread_multiplier": round(spread_mult, 6),
                "size_multiplier": round(size_mult, 6),
                "inventory_skew": round(skew, 8),
                "raw_inventory_skew": round(raw_skew, 8),
                "current_position": current_pos,
                "target_position": round(target_pos, 8),
                "bid_price": round(bid_price, 8),
                "ask_price": round(ask_price, 8),
                "base_qty": round(base_qty, 8),
                "qty": round(qty, 8),
                "guidance_issuance_ids": guidance_ids,
            }
            quotes.append(quote_record)

            if bid_price <= 0 or ask_price <= 0 or qty < 0.01:
                failures.append(
                    {
                        "code": "INVALID_QUOTE",
                        "symbol": sec.symbol,
                        "bid_price": bid_price,
                        "ask_price": ask_price,
                        "qty": qty,
                    }
                )
                continue

            cash = float(snap.cash)
            pos = float(snap.positions.get(symbol_upper, 0.0))

            # ── BUY ──
            can_buy = True
            buy_qty = qty
            if attack_side == "SELL":
                can_buy = False
                failures.append(
                    {
                        "code": "FLOW_DEFENSE_BUY_PAUSED",
                        "symbol": sec.symbol,
                        "side": "BUY",
                    }
                )
            required_cash = bid_price * qty
            if cash - required_cash < min_cash_reserve:
                can_buy = False
                failures.append(
                    {
                        "code": "CASH_RESERVE",
                        "symbol": sec.symbol,
                        "side": "BUY",
                        "cash": round(cash, 6),
                        "required_cash": round(required_cash, 6),
                        "min_cash_reserve": round(min_cash_reserve, 6),
                    }
                )
            cap_qty = max_position_per_symbol / fair
            if pos + qty > cap_qty:
                qty_buy = cap_qty - pos
                if qty_buy < float(self._cfg.min_qty):
                    can_buy = False
                    failures.append(
                        {
                            "code": "POSITION_CAP",
                            "symbol": sec.symbol,
                            "side": "BUY",
                            "position": pos,
                            "cap_qty": round(cap_qty, 6),
                            "min_qty": float(self._cfg.min_qty),
                        }
                    )
                else:
                    buy_qty = qty_buy
                    failures.append(
                        {
                            "code": "POSITION_CAP_CLAMPED",
                            "symbol": sec.symbol,
                            "side": "BUY",
                            "requested_qty": round(qty, 6),
                            "bounded_qty": round(buy_qty, 6),
                            "cap_qty": round(cap_qty, 6),
                        }
                    )
            if can_buy and buy_qty >= float(self._cfg.min_qty):
                try:
                    order_id, matches = submit_limit_order(
                        account_id=self._cfg.account_id,
                        symbol=sec.symbol,
                        side="BUY",
                        price=float(bid_price),
                        quantity=float(buy_qty),
                    )
                    order_entry = {
                        "order_id": order_id,
                        "symbol": sec.symbol,
                        "side": "BUY",
                        "order_type": "LIMIT",
                        "price": round(float(bid_price), 8),
                        "quantity": round(float(buy_qty), 8),
                        "guidance_issuance_ids": guidance_ids,
                        "status": "OPEN",
                    }
                    orders.append(order_entry)
                    filled = 0.0
                    for m in matches:
                        self._flow_detector.record_trade("SELL", 0)
                        all_matches.append(m)
                        fill, qty_filled = self._extract_fill(m, fallback_symbol=sec.symbol)
                        filled += qty_filled
                        fills.append(fill)
                    if filled >= buy_qty - 1e-9:
                        order_entry["status"] = "FILLED"
                        order_entry["liquidity"] = "FILLED"
                    elif filled > 0:
                        order_entry["status"] = "PARTIAL_FILLED"
                        order_entry["liquidity"] = "PARTIAL_LIQUIDITY"
                    else:
                        order_entry["liquidity"] = "NO_IMMEDIATE_COUNTERPARTY"
                    order_entry["filled_quantity"] = round(filled, 8)
                    if matches:
                        snap = get_snapshot(self._cfg.account_id)
                except ValueError as exc:
                    failures.append(
                        {
                            "code": "ORDER_REJECTED",
                            "symbol": sec.symbol,
                            "side": "BUY",
                            "detail": str(exc),
                        }
                    )
                    snap = get_snapshot(self._cfg.account_id)

            # ── SELL ──
            can_sell = True
            if attack_side == "BUY":
                can_sell = False
                failures.append(
                    {
                        "code": "FLOW_DEFENSE_SELL_PAUSED",
                        "symbol": sec.symbol,
                        "side": "SELL",
                    }
                )
            if pos <= 0:
                can_sell = False
                failures.append(
                    {
                        "code": "NO_INVENTORY",
                        "symbol": sec.symbol,
                        "side": "SELL",
                        "position": pos,
                    }
                )
            elif pos < float(self._cfg.min_qty):
                can_sell = False
                failures.append(
                    {
                        "code": "INVENTORY_BELOW_MIN_QTY",
                        "symbol": sec.symbol,
                        "side": "SELL",
                        "position": pos,
                        "min_qty": float(self._cfg.min_qty),
                    }
                )
            sell_qty = min(qty, pos)
            if can_sell and pos < qty:
                failures.append(
                    {
                        "code": "INVENTORY_CLAMPED",
                        "symbol": sec.symbol,
                        "side": "SELL",
                        "requested_qty": round(qty, 6),
                        "bounded_qty": round(sell_qty, 6),
                        "position": pos,
                    }
                )
            if can_sell and sell_qty >= float(self._cfg.min_qty):
                try:
                    order_id, matches = submit_limit_order(
                        account_id=self._cfg.account_id,
                        symbol=sec.symbol,
                        side="SELL",
                        price=float(ask_price),
                        quantity=float(sell_qty),
                    )
                    order_entry = {
                        "order_id": order_id,
                        "symbol": sec.symbol,
                        "side": "SELL",
                        "order_type": "LIMIT",
                        "price": round(float(ask_price), 8),
                        "quantity": round(float(sell_qty), 8),
                        "guidance_issuance_ids": guidance_ids,
                        "status": "OPEN",
                    }
                    orders.append(order_entry)
                    filled = 0.0
                    for m in matches:
                        self._flow_detector.record_trade("BUY", 0)
                        all_matches.append(m)
                        fill, qty_filled = self._extract_fill(m, fallback_symbol=sec.symbol)
                        filled += qty_filled
                        fills.append(fill)
                    if filled >= sell_qty - 1e-9:
                        order_entry["status"] = "FILLED"
                        order_entry["liquidity"] = "FILLED"
                    elif filled > 0:
                        order_entry["status"] = "PARTIAL_FILLED"
                        order_entry["liquidity"] = "PARTIAL_LIQUIDITY"
                    else:
                        order_entry["liquidity"] = "NO_IMMEDIATE_COUNTERPARTY"
                    order_entry["filled_quantity"] = round(filled, 8)
                    if matches:
                        snap = get_snapshot(self._cfg.account_id)
                except ValueError as exc:
                    failures.append(
                        {
                            "code": "ORDER_REJECTED",
                            "symbol": sec.symbol,
                            "side": "SELL",
                            "detail": str(exc),
                        }
                    )
                    snap = get_snapshot(self._cfg.account_id)

        if fills:
            outcome = "FILLED"
        elif orders:
            outcome = "QUOTED"
        else:
            outcome = "NO_QUOTES"

        guidance_attempt_failed = bool(guidance_info.get("available")) and not applied_guidance
        if record_trace or applied_guidance or guidance_attempt_failed:
            self._record_mm_trace(
                now=now_dt,
                health=health,
                mode=mode,
                base_spread=base_spread,
                effective_spread=(quotes[0]["effective_spread"] if quotes else base_spread),
                active_chains_count=active_chains_count,
                guidance_info=guidance_info,
                applied_guidance=applied_guidance,
                quotes=quotes,
                orders=orders,
                fills=fills,
                failures=failures,
                outcome=outcome,
                noticed=bool(applied_guidance) or not (
                    guidance_info.get("available") or guidance_info.get("skipped")
                ),
            )
        return all_matches

    @staticmethod
    def _extract_fill(m: MatchResult, *, fallback_symbol: str) -> Tuple[Dict[str, Any], float]:
        try:
            ev = m.executed_event.model_dump()
        except Exception:
            ev = {}
        if not isinstance(ev, dict):
            ev = {}
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else ev
        quantity = float(payload.get("quantity") or 0.0)
        fill = {
            "event_id": str(ev.get("event_id") or ""),
            "symbol": str(payload.get("symbol") or fallback_symbol),
            "price": float(payload.get("price") or 0.0),
            "quantity": quantity,
            "buy_account_id": payload.get("buy_account_id"),
            "sell_account_id": payload.get("sell_account_id"),
            "order_type": "LIMIT",
        }
        return fill, quantity

    # ------------------------------------------------------------------
    # Explanation trace
    # ------------------------------------------------------------------

    def _record_mm_trace(
        self,
        *,
        now: datetime,
        health: float,
        mode: MarketMakerMode,
        base_spread: Optional[float],
        effective_spread: Optional[float],
        active_chains_count: int,
        guidance_info: Dict[str, Any],
        applied_guidance: List[Dict[str, Any]],
        quotes: List[Dict[str, Any]],
        orders: List[Dict[str, Any]],
        fills: List[Dict[str, Any]],
        failures: List[Dict[str, Any]],
        outcome: str,
        noticed: bool,
    ) -> None:
        try:
            from ifrontier.services import market_reaction_trace as trace

            materials: List[Dict[str, Any]] = []
            for entry in applied_guidance:
                visible = _visible_variant(entry["variant_id"])
                materials.append(
                    {
                        "type": "system_guidance",
                        "authority": "room_scenario_snapshot",
                        "issuance_id": entry["issuance_id"],
                        "guidance_id": entry["guidance_id"],
                        "decision": entry["decision"],
                        "note": entry.get("note") or "",
                        "observation_kind": entry.get("observation_kind"),
                        "visible_news": visible,
                    }
                )
            materials.append(
                {
                    "type": "market_state",
                    "health": round(float(health), 8),
                    "mode": mode.value,
                    "base_spread": base_spread,
                    "effective_spread": effective_spread,
                    "quotes": quotes,
                }
            )
            try:
                snap = get_snapshot(self._cfg.account_id)
                account_material = {
                    "type": "account_state",
                    "cash": float(snap.cash),
                    "positions": dict(snap.positions or {}),
                }
            except Exception:
                account_material = {"type": "account_state", "unavailable": True}
            materials.append(account_material)

            received = {
                "trigger": "market_tick",
                "now": now.astimezone(timezone.utc).isoformat(),
                "active_chains_count": int(active_chains_count),
                "health": round(float(health), 8),
                "mode": mode.value,
            "guidance": {
                "available": [
                        {
                            "issuance_id": item["issuance"]["issuance_id"],
                            "guidance_id": item["issuance"]["guidance_id"],
                            "decision": item["target"].get("decision"),
                            "observation": item.get("observation"),
                        }
                        for item in (guidance_info.get("available") or [])
                ],
                "skipped": list(guidance_info.get("skipped") or []),
                "missed": list(guidance_info.get("missed") or []),
            },
            }
            applied_ids = [entry["issuance_id"] for entry in applied_guidance]
            judgment = {
                "mode": mode.value,
                "health": round(float(health), 8),
                "base_spread": base_spread,
                "effective_spread": effective_spread,
                "active_chains_count": int(active_chains_count),
                "guidance_applied": applied_guidance,
                "quotes": quotes,
                "why": (
                    [
                        f"trusted room-scenario guidance {entry['guidance_id']}:{entry['decision']} "
                        f"applied ({entry['observation_kind']})"
                        for entry in applied_guidance
                    ]
                    if applied_guidance
                    else ["ordinary inventory-aware quoting; no guidance applied"]
                ),
            }
            extra = {
                "guidance": {
                    "available": [
                        item["issuance"]["issuance_id"]
                        for item in (guidance_info.get("available") or [])
                    ],
                    "skipped": list(guidance_info.get("skipped") or []),
                    "missed": list(guidance_info.get("missed") or []),
                    "applied": applied_ids,
                },
                "quote_count": len(quotes),
                "order_count": len(orders),
                "fill_count": len(fills),
            }
            first_applied = applied_guidance[0] if applied_guidance else None
            first_observation = (
                (guidance_info.get("available") or [{}])[0].get("observation") or {}
            )
            trigger_event_id = str(
                first_observation.get("delivery_id")
                or first_observation.get("event_id")
                or ""
            )
            trace.record_trace(
                role=trace.ROLE_MARKET_MAKER,
                agent_id=self._cfg.account_id,
                account_id=self._cfg.account_id,
                trigger_type="market_tick",
                trigger_event_id=trigger_event_id,
                card_id=str(first_applied.get("card_id") or "") if first_applied else "",
                variant_id=str(first_applied.get("variant_id") or "") if first_applied else "",
                guidance_id=",".join(
                    str(entry.get("guidance_id") or "") for entry in applied_guidance
                ),
                noticed=bool(noticed),
                outcome=outcome,
                received=received,
                materials=materials,
                judgment=judgment,
                orders=orders,
                fills=fills,
                failures=failures,
                extra=extra,
                now=now,
            )
        except Exception:
            _log.exception("Failed to record market-maker reaction trace")

    @property
    def last_health(self) -> float:
        return self._last_health
