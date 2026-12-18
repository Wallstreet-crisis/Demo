from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
import re
from typing import Any, Dict, List, Optional, Tuple

from ifrontier.services.news_mutation_claims import (
    ClaimValidationError,
    claim_panel_text,
    default_claim_text,
    normalize_direction,
    normalize_visible_claim,
)
from ifrontier.services.news_patch import normalize_visible_text


@dataclass
class NewsSignal:
    signal_id: str
    variant_id: str
    created_at: datetime
    source_type: str
    news_kind: str
    author_id: str
    mutation_depth: int
    force_level: str
    reliability_prior: float
    deception_risk: float
    intensity: float
    direction_map: Dict[str, float] = field(default_factory=dict)
    sector_map: Dict[str, float] = field(default_factory=dict)
    market_bias: float = 0.0
    ttl_seconds: int = 1800
    cluster_id: str = ""
    # 新增行为绑定相关字段
    behavior_bindings: Dict[str, Any] = field(default_factory=dict)
    # Reader-chain provenance (visible input only; hidden truth never lands here)
    source_group: str = ""
    claim_text_conflict: bool = False
    visible_claim_text: str = ""
    visible_claim_panel: str = ""


@dataclass
class SymbolOutlook:
    symbol: str
    net_bias: float
    confidence: float
    urgency: float
    conflict: float
    corroboration: float
    independent_sources: int = 0


@dataclass(frozen=True)
class ReaderView:
    """Everything a reader (human or robot) may lawfully use about a version.

    Built from ``NewsService.get_variant_context`` only; it carries the
    visible text, visible version metadata, the author's *public* claim and
    the root source identity used for same-source folding.  Hidden world
    truth, future plot facts, writer risk parameters and other unauthorised
    material are structurally absent.
    """

    variant_id: str
    source_group: str
    text: str
    author_id: str
    mutation_depth: int
    kind: str
    symbols: Tuple[str, ...] = ()
    visible_claim: Optional[Dict[str, Any]] = None
    claim_text: str = ""
    claim_panel: str = ""
    parent_variant_id: Optional[str] = None
    published_at: str = ""

    def robot_news_text(self) -> str:
        """Visible body text + author summary + fixed structured-claim panel.

        The structured panel is appended independently of the summary so a
        custom ``claim_text`` can never hide or override a structured
        recommendation (design 21 section 10).
        """
        text = str(self.text or "")
        parts: List[str] = [text] if text else []
        claim_text = str(self.claim_text or "").strip()
        if claim_text and claim_text not in text:
            parts.append(claim_text)
        panel = str(self.claim_panel or "").strip() or claim_panel_text(self.visible_claim)
        if panel and panel not in text and panel not in claim_text:
            parts.append(panel)
        return "\n".join(parts)


# Deterministic visible-text polarity.  This is deliberately a small,
# inspectable lexicon rather than a semantic model: robots may only use what
# readers can see, and the same visible text must always produce the same
# judgment.  Negated bad news ("未断", "尚未收到挤兑报告") flips sign.
_NEGATIVE_TERMS: Tuple[str, ...] = tuple(
    sorted(
        {
            "断裂", "停运", "中断", "故障", "事故", "泄漏", "亏损", "下跌", "停牌",
            "违约", "破产", "调查", "诉讼", "禁令", "危机", "战争", "冲突", "袭击",
            "爆炸", "挤兑", "崩盘", "停产", "召回", "失败", "下调", "利空", "风险",
            "取消", "撤回", "终止", "拒绝", "延误", "延迟", "推迟", "削减", "裁员",
            "制裁", "处罚", "罚款", "断", "跌", "停",
            "看跌", "看空", "做空", "卖出", "减持", "抛售",
            "outage", "shutdown", "default", "bankrupt", "lawsuit", "suspend",
            "bearish", "negative", "attack", "recall", "crisis", "crash", "drop",
            "fall", "halt", "leak", "loss", "probe", "fail", "down", "war", "ban",
        },
        key=len,
        reverse=True,
    )
)
_POSITIVE_TERMS: Tuple[str, ...] = tuple(
    sorted(
        {
            "恢复", "完好", "正常", "盈利", "增长", "成功", "突破", "签约", "订单",
            "上涨", "利好", "稳定", "安全", "上升", "改善", "超预期",
            "看涨", "看多", "做多", "买入", "增持",
            "recovery", "breakthrough", "positive", "improve", "growth", "profit",
            "success", "stable", "order", "gain", "rise", "safe", "bull", "beat",
            "up", "deal",
        },
        key=len,
        reverse=True,
    )
)
_NEGATION_CN = ("尚未", "并未", "没有", "并非", "不是", "否认", "澄清", "排除", "解除", "不存在", "未发生", "未", "无")
_NEGATION_EN = ("not", "no", "never", "without", "denied", "denies", "cleared", "ruled out", "isn't", "wasn't", "didn't")


def _term_positions(text: str, term: str) -> List[int]:
    if term.isascii():
        pattern = r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])"
        return [match.start() for match in re.finditer(pattern, text)]
    positions: List[int] = []
    start = 0
    while True:
        found = text.find(term, start)
        if found < 0:
            break
        positions.append(found)
        start = found + len(term)
    return positions


def _is_negated(text: str, position: int, term: str) -> bool:
    prefix = text[max(0, position - 24) : position]
    if term.isascii():
        lowered = prefix.lower()
        return any(
            re.search(r"(?<![a-z])" + re.escape(marker) + r"(?![a-z])", lowered)
            for marker in _NEGATION_EN
        )
    window = prefix[-4:]
    if any(marker in window for marker in _NEGATION_CN):
        return True
    tail = prefix[-12:]
    return any(marker in tail for marker in ("尚未", "并未", "没有", "并非", "不存在", "未发生"))


def visible_text_polarity(text: Any) -> float:
    """Deterministic direction score in [-1, 1] from visible text only."""
    normalized = normalize_visible_text(text).lower()
    if not normalized:
        return 0.0
    score = 0
    for term in _NEGATIVE_TERMS:
        for position in _term_positions(normalized, term):
            score += 1 if _is_negated(normalized, position, term) else -1
    for term in _POSITIVE_TERMS:
        for position in _term_positions(normalized, term):
            score += -1 if _is_negated(normalized, position, term) else 1
    if score == 0:
        return 0.0
    # One unambiguous visible directional term is enough to express a claim;
    # the magnitude saturates at 1.0 and the sign is what readers judge.
    return 1.0 if score > 0 else -1.0


def _claim_direction_score(claim: Optional[Dict[str, Any]]) -> Optional[float]:
    if not claim:
        return None
    impact_map = claim.get("impact_map") or {}
    if isinstance(impact_map, dict) and impact_map:
        scores = [
            NewsIntelligenceEngine._direction_to_score(direction)
            for direction in impact_map.values()
        ]
        if scores:
            return sum(scores) / len(scores)
    direction = claim.get("direction")
    if direction:
        return NewsIntelligenceEngine._direction_to_score(direction)
    return None


def _summary_polarity(view: ReaderView) -> float:
    """Visible polarity of an author-written summary only.

    The auto-derived summary (``default_claim_text``) is a restatement of the
    structured fields and is deliberately excluded, so it can neither
    double-count a direction nor manufacture a conflict.
    """
    claim = view.visible_claim or {}
    text = str(view.claim_text or "").strip()
    if not text or text == default_claim_text(claim):
        return 0.0
    return visible_text_polarity(text)


def _reader_direction_map(view: ReaderView) -> Tuple[Dict[str, float], bool]:
    """Structured public claim first, visible text polarity otherwise; no hidden truth.

    * ``impact_map`` is the author's per-symbol structured statement; a
      top-level ``direction`` fills card symbols not listed in ``impact_map``.
    * With no structured direction, the visible body text polarity is used
      (unchanged from the pre-claim behavior).  A summary without structured
      fields is readable prose; it never overrides the body's deterministic
      polarity and is never auto-extracted into a direction on its own.
    * ``conflict`` is true when the body text or a custom summary visibly
      contradicts the structured claim.  The claim's ``intensity``,
      ``market_bias`` and ``ttl_seconds`` are author self-reports and never
      enter the direction map or system strength.
    """
    symbols = [str(symbol).upper() for symbol in view.symbols if str(symbol or "").strip()]
    claim = view.visible_claim or {}
    impact_map = claim.get("impact_map") if isinstance(claim.get("impact_map"), dict) else {}
    direction_field = (
        normalize_direction(claim.get("direction")) if claim.get("direction") is not None else None
    )
    body_score = visible_text_polarity(view.text)
    summary_score = _summary_polarity(view)
    claim_score = _claim_direction_score(claim)
    structured = claim_score is not None
    direction_map: Dict[str, float] = {}
    for symbol, direction in (impact_map or {}).items():
        direction_map[str(symbol).upper()] = NewsIntelligenceEngine._direction_to_score(direction)
    if not symbols:
        symbols = list(direction_map.keys())
    if direction_map:
        for symbol in symbols:
            if symbol in direction_map:
                continue
            if direction_field is not None:
                direction_map[symbol] = NewsIntelligenceEngine._direction_to_score(direction_field)
            elif claim_score is not None:
                direction_map[symbol] = float(claim_score)
            else:
                direction_map[symbol] = float(body_score)
    else:
        if claim_score is not None:
            base = float(claim_score)
        else:
            base = float(body_score)
        for symbol in symbols:
            direction_map[symbol] = base
    text_conflict = False
    if structured and claim_score is not None and any(
        abs(value) > 0.15 for value in direction_map.values()
    ):
        if abs(body_score) > 0.15 and body_score * claim_score < 0:
            text_conflict = True
        if abs(summary_score) > 0.15 and summary_score * claim_score < 0:
            text_conflict = True
    return direction_map, text_conflict


def build_reader_view(*, variant_id: str, ctx: Dict[str, Any] | None) -> ReaderView:
    """Build a strictly reader-visible view from a safe variant context."""
    source = dict(ctx or {})
    claim: Optional[Dict[str, Any]] = None
    claim_text = str(source.get("claim_text") or "")
    claim_panel = ""
    raw_claim = source.get("visible_claim")
    if isinstance(raw_claim, dict) and raw_claim:
        try:
            normalized = normalize_visible_claim(raw_claim)
        except ClaimValidationError:
            normalized = None
        if normalized is not None:
            claim = normalized["claim"]
            claim_text = normalized["claim_text"]
            claim_panel = normalized["claim_panel"]
    elif claim_text:
        claim_text = claim_text.strip()
    raw_symbols = source.get("symbols") or []
    symbols: List[str] = []
    seen = set()
    for raw in raw_symbols:
        symbol = str(raw or "").strip().upper()
        if symbol and symbol not in seen:
            seen.add(symbol)
            symbols.append(symbol)
    source_group = str(
        source.get("source_id")
        or source.get("card_id")
        or source.get("root_variant_id")
        or variant_id
    )
    return ReaderView(
        variant_id=str(variant_id),
        source_group=source_group,
        text=str(source.get("text") or ""),
        author_id=str(source.get("author_id") or "system"),
        mutation_depth=int(source.get("mutation_depth") or 0),
        kind=str(source.get("kind") or "UNKNOWN").upper(),
        symbols=tuple(symbols),
        visible_claim=claim,
        claim_text=claim_text,
        claim_panel=claim_panel,
        parent_variant_id=(str(source.get("parent_variant_id")) if source.get("parent_variant_id") else None),
        published_at=str(source.get("published_at") or ""),
    )


class NewsIntelligenceEngine:
    """Lightweight news aggregation engine.

    目标：
    1) 聚合同类新闻并做饱和叠加，避免无限放大；
    2) 支持时效衰减；
    3) 支持同一新闻对多标的相反影响。
    """

    def __init__(self) -> None:
        self._signals: List[NewsSignal] = []

    def build_signal(
        self,
        *,
        variant_id: str,
        news_text: str,
        symbols: List[str],
        truth_payload: Dict[str, Any],
        author_id: str,
        mutation_depth: int,
        force: bool,
        now: datetime | None = None,
    ) -> NewsSignal:
        """Trusted system-path signal builder (``truth_payload`` overrides).

        Kept for internal/system callers and legacy tests; the robot reader
        chain uses ``build_reader_signal`` and never passes hidden truth here.
        Player-supplied claim fields are not routed through this builder.
        """
        now = now or datetime.now(timezone.utc)
        payload = truth_payload or {}
        news_kind = str(payload.get("kind") or "UNKNOWN").upper()

        source_type = "system" if author_id == "system" else "player"
        if str(author_id).startswith("bot:"):
            source_type = "bot"

        force_level = "HARD" if force else ("SOFT" if str(payload.get("system_spawn") or "").lower() in {"1", "true"} else "NONE")

        direction_map: Dict[str, float] = {}
        impact_map = payload.get("impact_map") or {}
        if isinstance(impact_map, dict) and impact_map:
            for sym, direction in impact_map.items():
                direction_map[str(sym).upper()] = self._direction_to_score(direction)

        # 回退：若没给 impact_map，使用 direction 应用于显式 symbols
        if not direction_map:
            base_dir = self._direction_to_score(payload.get("direction"))
            for s in symbols:
                direction_map[str(s).upper()] = base_dir

        # 多层影响：允许 market bias，且优先使用 truth_payload 的预置参数
        market_bias = 0.0
        if news_kind in {"WORLD_EVENT", "MAJOR_EVENT"}:
            market_bias = 0.2 if sum(direction_map.values()) >= 0 else -0.2
        market_bias = float(payload.get("market_bias", market_bias) or 0.0)

        reliability_prior = float(
            payload.get("reliability_prior", self._source_reliability(source_type=source_type, news_kind=news_kind))
            or self._source_reliability(source_type=source_type, news_kind=news_kind)
        )
        deception_risk = float(
            payload.get(
                "deception_risk",
                self._deception_risk(source_type=source_type, news_kind=news_kind, mutation_depth=mutation_depth),
            )
            or self._deception_risk(source_type=source_type, news_kind=news_kind, mutation_depth=mutation_depth)
        )
        intensity = float(
            payload.get("intensity", self._intensity(news_kind=news_kind, force_level=force_level, news_text=news_text))
            or self._intensity(news_kind=news_kind, force_level=force_level, news_text=news_text)
        )
        ttl_seconds = int(payload.get("ttl_seconds", self._ttl_by_kind(news_kind)) or self._ttl_by_kind(news_kind))

        cluster_id = self._build_cluster_id(
            variant_id=variant_id,
            news_kind=news_kind,
            direction_map=direction_map,
            text=news_text,
        )

        # 提取 behavior_bindings
        # 已经在 NewsService.create_card 中合并到了 truth_payload
        bindings = {}
        for k, v in payload.items():
            if k in {
                "market_volatility", "sentiment_shift", "price_impact", 
                "insider_trading_signal", "institutional_bias", 
                "target_price_modifier", "sector_wide_impact", 
                "fundamental_shift", "macro_regime_change", "global_liquidity_delta"
            }:
                bindings[k] = v

        return NewsSignal(
            signal_id=f"sig:{variant_id}",
            variant_id=variant_id,
            created_at=now,
            source_type=source_type,
            news_kind=news_kind,
            author_id=author_id,
            mutation_depth=int(mutation_depth),
            force_level=force_level,
            reliability_prior=float(reliability_prior),
            deception_risk=float(deception_risk),
            intensity=float(intensity),
            direction_map=direction_map,
            sector_map={},
            market_bias=float(market_bias),
            ttl_seconds=int(ttl_seconds),
            cluster_id=cluster_id,
            behavior_bindings=bindings,
        )

    def ingest(self, signal: NewsSignal) -> None:
        self._signals.append(signal)
        # 控制内存，保留最近 300 条信号足够驱动短中期行为
        if len(self._signals) > 300:
            self._signals = self._signals[-300:]

    def build_reader_signal(
        self,
        view: ReaderView,
        *,
        force: bool = False,
        now: datetime | None = None,
    ) -> NewsSignal:
        """Build a signal from reader-visible material only.

        This is the only builder used by the robot chain.  Direction comes
        from the author's public claim or from deterministic visible-text
        polarity; the card's hidden ``truth_payload``, ``risk_roll`` and future
        plot facts are never consulted.  Same-source versions (root card id)
        share a cluster so forwards/retellings/rewrites of one source cannot
        masquerade as independent witnesses.

        Player-supplied ``intensity``, ``market_bias`` and ``ttl_seconds`` in
        the visible claim are author self-reports: they are displayed to
        readers (see ``claim_panel_text``) but never set system shock
        strength, market bias or TTL here.  Strength and TTL come from the
        existing system parameters: card kind, ``force`` and the reader's own
        strategy (``symbol_outlook``); a visible text/claim contradiction
        only discounts intensity.
        """
        now = now or datetime.now(timezone.utc)
        direction_map, text_conflict = _reader_direction_map(view)
        claim = dict(view.visible_claim or {})
        news_kind = str(view.kind or "UNKNOWN").upper()
        author_id = str(view.author_id or "system")
        source_type = "system" if author_id == "system" else "player"
        if author_id.startswith("bot:"):
            source_type = "bot"
        force_level = "HARD" if force else "NONE"

        # System-derived market bias only; claim.market_bias is an author
        # self-report and is ignored for signal strength.
        if news_kind in {"WORLD_EVENT", "MAJOR_EVENT"} and any(
            abs(value) > 1e-9 for value in direction_map.values()
        ):
            market_bias = 0.2 if sum(direction_map.values()) >= 0 else -0.2
        else:
            market_bias = 0.0

        reliability_prior = self._source_reliability(
            source_type=source_type, news_kind=news_kind
        )
        deception_risk = self._deception_risk(
            source_type=source_type,
            news_kind=news_kind,
            mutation_depth=view.mutation_depth,
        )
        # System-derived intensity only; claim.intensity is an author
        # self-report and never sets shock strength.
        intensity = self._intensity(
            news_kind=news_kind, force_level=force_level, news_text=view.text
        )
        if text_conflict:
            # Visible text and the published claim contradict each other;
            # readers can see the conflict, so the signal is weaker.
            intensity = max(0.1, intensity * 0.75)
        # System-derived TTL only; a claimant cannot extend or shorten the
        # system's attention window through claim.ttl_seconds.
        ttl_seconds = self._ttl_by_kind(news_kind)

        if view.source_group:
            targets = ",".join(sorted(direction_map.keys() or [str(s) for s in view.symbols]))
            cluster_id = f"READER|{news_kind}|src:{view.source_group}|{targets}"
        else:
            cluster_id = self._build_cluster_id(
                variant_id=view.variant_id,
                news_kind=news_kind,
                direction_map=direction_map,
                text=view.text,
            )
        return NewsSignal(
            signal_id=f"sig:{view.variant_id}",
            variant_id=view.variant_id,
            created_at=now,
            source_type=source_type,
            news_kind=news_kind,
            author_id=author_id,
            mutation_depth=int(view.mutation_depth),
            force_level=force_level,
            reliability_prior=float(reliability_prior),
            deception_risk=float(deception_risk),
            intensity=float(intensity),
            direction_map=direction_map,
            sector_map={},
            market_bias=float(market_bias),
            ttl_seconds=int(ttl_seconds),
            cluster_id=cluster_id,
            behavior_bindings={},
            source_group=str(view.source_group or ""),
            claim_text_conflict=bool(text_conflict),
            visible_claim_text=str(view.claim_text or ""),
            visible_claim_panel=str(view.claim_panel or claim_panel_text(claim)),
        )

    def symbol_outlook(
        self,
        *,
        symbol: str,
        now: datetime | None = None,
        rumor_sensitivity: float = 1.0,
        risk_appetite: float = 1.0,
    ) -> SymbolOutlook:
        now = now or datetime.now(timezone.utc)
        sym = str(symbol).upper()

        signed = 0.0
        absolute = 0.0
        corroboration = 0.0
        independent_sources = 0
        within_conflict = 0.0
        by_cluster_signed: Dict[str, float] = {}
        by_cluster_abs: Dict[str, float] = {}
        by_cluster_count: Dict[str, int] = {}

        for s in self._signals:
            if sym not in s.direction_map and abs(float(s.market_bias)) < 1e-9:
                continue

            age_seconds = max((now - s.created_at).total_seconds(), 0.0)
            if age_seconds > float(s.ttl_seconds):
                continue

            decay = self._decay(age_seconds=age_seconds, ttl_seconds=s.ttl_seconds)
            force_boost = 2.0 if s.force_level == "HARD" else (1.2 if s.force_level == "SOFT" else 1.0)

            reliability = float(s.reliability_prior) * (1.0 - float(s.deception_risk) * max(0.2, 1.1 - rumor_sensitivity))
            weight = float(s.intensity) * float(decay) * float(force_boost) * max(0.05, reliability)

            bindings = dict(s.behavior_bindings or {})

            market_volatility = float(bindings.get("market_volatility") or 0.0)
            if abs(market_volatility) > 1e-9:
                weight *= max(0.5, min(2.0, 1.0 + market_volatility))

            institutional_bias = float(bindings.get("institutional_bias") or 0.0)
            if abs(institutional_bias) > 1e-9:
                weight *= max(0.7, min(1.8, 1.0 + institutional_bias))

            sym_bias = float(s.direction_map.get(sym, 0.0)) + float(s.market_bias)

            price_impact = float(bindings.get("price_impact") or 0.0)
            if abs(price_impact) > 1e-9:
                sym_bias *= max(0.6, min(2.2, 1.0 + price_impact))

            tpm = float(bindings.get("target_price_modifier") or 1.0)
            if abs(tpm - 1.0) > 1e-9:
                sym_bias *= max(0.6, min(2.5, tpm))

            liquidity_delta = float(bindings.get("global_liquidity_delta") or 0.0)
            if abs(liquidity_delta) > 1e-9:
                sym_bias += max(-0.5, min(0.5, liquidity_delta))

            if bool(bindings.get("macro_regime_change")):
                weight *= 1.1

            if s.claim_text_conflict:
                weight *= 0.7

            contribution = weight * sym_bias

            # 同簇饱和累加，避免重复新闻无限放大。同源（同 cluster）的
            # 相反主张互相抵消并记为冲突，不当作多份独立证据。
            by_cluster_signed[s.cluster_id] = by_cluster_signed.get(s.cluster_id, 0.0) + contribution
            by_cluster_abs[s.cluster_id] = by_cluster_abs.get(s.cluster_id, 0.0) + abs(contribution)
            by_cluster_count[s.cluster_id] = by_cluster_count.get(s.cluster_id, 0) + 1

        if by_cluster_signed:
            # Same-source repetitions share the cluster's *mean* contribution:
            # ten forwards cannot manufacture ten independent witnesses, while
            # repeated exposure adds only a small bounded attention bump.
            # Different sources are separate clusters and therefore add up.
            saturated_values: List[float] = []
            for cid, total in by_cluster_signed.items():
                count = max(1, int(by_cluster_count.get(cid, 1)))
                mean = total / float(count)
                attention = 1.0 + min(0.25, 0.08 * math.log1p(count - 1))
                saturated_values.append(1.4 * math.tanh(mean / 1.1) * attention)
            signed = float(sum(saturated_values))
            absolute = float(sum(abs(v) for v in saturated_values))
            independent_sources = int(sum(1 for v in saturated_values if abs(v) > 0.02))
            corroboration = min(1.0, float(independent_sources) / 3.0)
            total_abs = float(sum(by_cluster_abs.values()))
            opposing = float(
                sum(
                    max(0.0, by_cluster_abs[cid] - abs(by_cluster_signed[cid]))
                    for cid in by_cluster_abs
                )
            )
            within_conflict = min(1.0, opposing / total_abs) if total_abs > 1e-9 else 0.0

        conflict = 0.0
        if absolute > 1e-9:
            conflict = max(0.0, min(1.0, (absolute - abs(signed)) / absolute))
        conflict = max(conflict, within_conflict)

        net_bias = max(-1.0, min(1.0, signed))
        confidence = max(0.05, min(1.0, abs(net_bias) * (1.0 - 0.55 * conflict) + 0.1 * corroboration))

        urgency = max(0.0, min(1.0, 0.65 * abs(net_bias) + 0.25 * conflict + 0.2 * (1.0 - risk_appetite)))
        if abs(net_bias) >= 0.35 and confidence >= 0.55:
            urgency = max(urgency, 0.45)

        if any(bool((s.behavior_bindings or {}).get("insider_trading_signal")) for s in self._signals):
            urgency = max(urgency, 0.55)

        return SymbolOutlook(
            symbol=sym,
            net_bias=float(net_bias),
            confidence=float(confidence),
            urgency=float(urgency),
            conflict=float(conflict),
            corroboration=float(corroboration),
            independent_sources=int(independent_sources),
        )

    @staticmethod
    def _direction_to_score(direction: Any) -> float:
        d = str(direction or "").upper()
        if d in {"UP", "BULL", "BULLISH", "BUY"}:
            return 1.0
        if d in {"DOWN", "BEAR", "BEARISH", "SELL"}:
            return -1.0
        if d in {"STABLE", "NEUTRAL", "HOLD"}:
            return 0.0
        try:
            return max(-1.0, min(1.0, float(direction)))
        except Exception:
            return 0.0

    @staticmethod
    def _source_reliability(*, source_type: str, news_kind: str) -> float:
        if source_type == "system" and news_kind in {"WORLD_EVENT", "MAJOR_EVENT", "EARNINGS", "DISCLOSURE"}:
            return 0.92
        if news_kind in {"RUMOR", "LEAK", "OMEN"}:
            return 0.42
        if source_type == "player":
            return 0.55
        return 0.65

    @staticmethod
    def _deception_risk(*, source_type: str, news_kind: str, mutation_depth: int) -> float:
        base = 0.1
        if news_kind in {"RUMOR", "LEAK", "OMEN"}:
            base = 0.45
        if source_type == "player":
            base += 0.15
        base += min(max(mutation_depth, 0), 5) * 0.06
        return max(0.0, min(0.95, base))

    @staticmethod
    def _intensity(*, news_kind: str, force_level: str, news_text: str) -> float:
        base = 0.45
        if news_kind in {"WORLD_EVENT", "MAJOR_EVENT"}:
            base = 0.9
        elif news_kind in {"EARNINGS", "DISCLOSURE"}:
            base = 0.7
        elif news_kind in {"RUMOR", "LEAK", "OMEN"}:
            base = 0.5

        text_up = str(news_text or "").upper()
        if any(k in text_up for k in ["WAR", "CRISIS", "停产", "挤兑", "崩盘", "禁令"]):
            base += 0.12
        if force_level == "HARD":
            base += 0.2
        return max(0.1, min(1.0, base))

    @staticmethod
    def _ttl_by_kind(news_kind: str) -> int:
        if news_kind in {"WORLD_EVENT", "MAJOR_EVENT"}:
            return 4 * 3600
        if news_kind in {"EARNINGS", "DISCLOSURE"}:
            return 2 * 3600
        if news_kind in {"RUMOR", "LEAK", "OMEN"}:
            return 20 * 60
        return 45 * 60

    @staticmethod
    def _decay(*, age_seconds: float, ttl_seconds: int) -> float:
        half_life = max(float(ttl_seconds) * 0.5, 60.0)
        return math.pow(2.0, -float(age_seconds) / half_life)

    @staticmethod
    def _build_cluster_id(*, variant_id: str, news_kind: str, direction_map: Dict[str, float], text: str) -> str:
        # 相似新闻聚类：按 kind + 目标集合 + 方向签名 + 文本前缀
        target_sig = ",".join(sorted(f"{k}:{round(v, 2)}" for k, v in direction_map.items()))
        prefix = str(text or "").strip().lower()[:80]
        if not prefix:
            prefix = variant_id
        return f"{news_kind}|{target_sig}|{prefix}"
