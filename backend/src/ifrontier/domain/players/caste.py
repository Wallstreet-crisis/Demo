from __future__ import annotations

"""玩家阶级/入局资产配置.

这里先内置几种简单阶级，后续可以根据设计文档扩展或改成从配置文件加载.

注意: 这些只是"创世分配"规则, 一旦账户创建完成, 后续所有资产变化都必须通过撮合+账本执行.
"""

import math
import random
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Dict


@dataclass(frozen=True)
class CasteConfig:
    caste_id: str
    initial_cash: float
    initial_positions: Dict[str, float]


# 简单示例配置: 后续可以根据游戏阶级系统再细调数值
_CASTE_CONFIGS: Dict[str, CasteConfig] = {
    # 精英阶层: 高起步资金, 无初始持仓
    "ELITE": CasteConfig(
        caste_id="ELITE",
        initial_cash=1_000_000.0,
        initial_positions={},
    ),
    # 中产阶层: 中等资金
    "MIDDLE": CasteConfig(
        caste_id="MIDDLE",
        initial_cash=200_000.0,
        initial_positions={},
    ),
    # 工薪阶层: 较低资金
    "WORKING": CasteConfig(
        caste_id="WORKING",
        initial_cash=50_000.0,
        initial_positions={},
    ),
}

# Startup/onboarding policy defaults.  These mirror the client's displayed
# 0.1 / 0.3 / 0.6 odds but are now authoritative on the server; rooms may
# override allowed castes and/or weights in ``RoomGameSettings``.
DEFAULT_CASTE_IDS: tuple[str, ...] = ("ELITE", "MIDDLE", "WORKING")
DEFAULT_ONBOARDING_WEIGHTS: Dict[str, float] = {
    "ELITE": 0.1,
    "MIDDLE": 0.3,
    "WORKING": 0.6,
}
ONBOARDING_MODES: tuple[str, ...] = ("draw", "choose")


def get_caste_config(caste_id: str) -> CasteConfig | None:
    return _CASTE_CONFIGS.get(caste_id.upper())


def list_caste_ids() -> tuple[str, ...]:
    """Known caste ids in their canonical display/draw order."""
    return tuple(_CASTE_CONFIGS.keys())


def _random_unit() -> float:
    """Indirection for deterministic tests (monkeypatch this, not random)."""
    return random.random()


def resolve_onboarding_policy(
    *,
    mode: str | None = None,
    allowed_castes: Iterable[str] | None = None,
    weights: Mapping[str, float] | None = None,
) -> tuple[str, tuple[str, ...], Dict[str, float]]:
    """Validate/normalize effective room onboarding rules.

    Returns ``(mode, allowed_castes, effective_weights)`` where
    ``effective_weights`` covers every allowed caste.  With no explicit
    weights the built-in 0.1/0.3/0.6 defaults are used (restricted to the
    allowed set); an explicit weight map supplies the weights and missing
    allowed castes get weight 0.
    """
    mode_text = str(mode or "draw").strip().lower()
    if mode_text not in ONBOARDING_MODES:
        raise ValueError(f"onboarding_mode must be one of {ONBOARDING_MODES}")

    if allowed_castes is None:
        allowed = list(DEFAULT_CASTE_IDS)
    else:
        allowed = []
        seen: set[str] = set()
        for raw in allowed_castes:
            cid = str(raw or "").strip().upper()
            if not cid or get_caste_config(cid) is None:
                raise ValueError(f"unknown onboarding caste: {raw!r}")
            if cid not in seen:
                seen.add(cid)
                allowed.append(cid)
        if not allowed:
            raise ValueError("onboarding_allowed_castes must not be empty")

    if mode_text == "choose" and not allowed:
        raise ValueError("onboarding_mode='choose' requires allowed castes")

    effective: Dict[str, float] = {}
    for cid in allowed:
        if weights is not None:
            raw_weight = weights.get(cid, 0.0)
        else:
            raw_weight = DEFAULT_ONBOARDING_WEIGHTS.get(cid, 0.0)
        try:
            value = float(raw_weight)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid onboarding weight for {cid}: {raw_weight!r}") from exc
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"invalid onboarding weight for {cid}: {raw_weight!r}")
        effective[cid] = value
    if sum(effective.values()) <= 0:
        raise ValueError("onboarding weights for allowed castes must sum to > 0")
    return mode_text, tuple(allowed), effective


def draw_onboarding_caste(
    *,
    allowed_castes: Iterable[str] | None = None,
    weights: Mapping[str, float] | None = None,
    rng: Callable[[], float] | None = None,
) -> CasteConfig:
    """Draw one approved caste using the room's effective weights.

    Intervals are cumulative in the allowed-caste order; ``[0, w0)`` picks the
    first caste, etc.  A zero-weight caste can never be drawn.
    """
    _, allowed, effective = resolve_onboarding_policy(
        mode="draw", allowed_castes=allowed_castes, weights=weights
    )
    total = sum(effective[cid] for cid in allowed)
    draw = float((rng or _random_unit)())
    if math.isnan(draw):
        draw = 0.0
    draw = max(0.0, min(draw, 1.0))
    cumulative = 0.0
    chosen = ""
    for cid in allowed:
        weight = effective[cid]
        if weight <= 0:
            continue
        cumulative += weight
        threshold = cumulative / total
        if draw < threshold or cid == allowed[-1]:
            chosen = cid
            break
    if not chosen:
        # Rounding fallback: last allowed caste with a positive weight.
        for cid in reversed(allowed):
            if effective[cid] > 0:
                chosen = cid
                break
    cfg = get_caste_config(chosen)
    if cfg is None:  # pragma: no cover - validation above makes this unreachable
        raise ValueError(f"no caste configuration for {chosen!r}")
    return cfg
