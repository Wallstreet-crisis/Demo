from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from ifrontier.infra.sqlite.ledger import AccountSnapshot, get_snapshot
from ifrontier.infra.sqlite.market import get_last_price


@dataclass(frozen=True)
class AccountValuation:
    account_id: str
    cash: float
    positions: Dict[str, float]
    equity_value: float
    total_value: float
    discount_factor: float
    prices: Dict[str, Optional[float]]
    missing_prices: List[str] = field(default_factory=list)


def _validate_discount_factor(discount_factor: float) -> float:
    try:
        factor = float(discount_factor)
    except (TypeError, ValueError) as exc:
        raise ValueError("discount_factor must be a finite number >= 0") from exc
    if not math.isfinite(factor):
        raise ValueError("discount_factor must be finite and >= 0")
    if factor < 0:
        raise ValueError("discount_factor must be >= 0")
    return factor


def value_snapshot(
    snap: AccountSnapshot, *, discount_factor: float = 1.0
) -> AccountValuation:
    """Value an account snapshot consistently for user valuation and settlement."""
    factor = _validate_discount_factor(discount_factor)

    try:
        cash = float(snap.cash)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid account cash") from exc
    if not math.isfinite(cash):
        raise ValueError("Invalid account cash")

    equity_value = 0.0
    prices: Dict[str, Optional[float]] = {}
    missing_prices: List[str] = []
    for raw_symbol, raw_qty in (snap.positions or {}).items():
        symbol = str(raw_symbol)
        try:
            q = float(raw_qty)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid position quantity for {symbol}") from exc
        if not math.isfinite(q):
            raise ValueError(f"Invalid position quantity for {symbol}")
        if abs(q) < 1e-12:
            continue
        if q < 0:
            raise ValueError(f"Negative position quantity for {symbol}")

        px = get_last_price(symbol)
        if px is None:
            prices[symbol] = None
            missing_prices.append(symbol)
            continue
        try:
            price = float(px)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid price for {symbol}") from exc
        if not math.isfinite(price):
            raise ValueError(f"Invalid price for {symbol}")
        prices[symbol] = price
        equity_value += q * price * factor

    total_value = cash + equity_value
    if not math.isfinite(equity_value) or not math.isfinite(total_value):
        raise ValueError("Invalid account valuation")

    return AccountValuation(
        account_id=snap.account_id,
        cash=cash,
        positions=dict(snap.positions or {}),
        equity_value=float(equity_value),
        total_value=float(total_value),
        discount_factor=factor,
        prices=prices,
        missing_prices=missing_prices,
    )


def value_account(*, account_id: str, discount_factor: float = 1.0) -> AccountValuation:
    _validate_discount_factor(discount_factor)
    snap: AccountSnapshot = get_snapshot(account_id)
    return value_snapshot(snap, discount_factor=discount_factor)
