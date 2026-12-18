"""Integer-cent cumulative pricing configuration for mutation and inspection.

Kept separate from the service so the formula, rounding and environment
configuration have one small, reviewable home.  Every value is read per call
so tests can monkeypatch environment variables.

Mutation units now cover both visible layers of a version:

* body-text units are the visible grapheme edit distance (``news_patch``);
* claim-panel units are the deterministic structured-claim edit units and
  author-written free-text claim edits (``news_mutation_claims``), minus the
  direction waiver when the body-text edit already expresses the same
  direction change.

Both share the same per-player, per-source-file cumulative sequence, so the
existing ``F(n+k) - F(n)`` formula and configuration remain unchanged.  There
is no per-symbol, price-impact or severity multiplier.  Inspection still
counts only visible character windows.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from typing import Any, Dict, Optional

from ifrontier.infra.sqlite.news_mutation import OP_INSPECT, OP_MUTATE
from ifrontier.services.game_time import economic_now, parse_time_utc

MUTATION_OP = OP_MUTATE
INSPECTION_OP = OP_INSPECT
_BROADCAST_EVENT_TYPES = ("news.broadcasted", "EventType.NEWS_BROADCASTED")
_PRICING_VERSION = "cumulative-cents-v2"
_GENERIC_PARENT_ERROR = "parent variant not found"
_GENERIC_VARIANT_ERROR = "variant not accessible"
_GENERIC_QUOTE_ERROR = "quote does not match submitted content; re-quote required"
_GENERIC_STALE_QUOTE = "quote stale; re-quote required"


class NewsMutationError(ValueError):
    """Expected business refusal with a safe message and HTTP status."""

    def __init__(self, detail: str, *, status_code: int = 400, code: str = "NEWS_MUTATION_ERROR") -> None:
        super().__init__(detail)
        self.detail = str(detail)
        self.status_code = int(status_code)
        self.code = str(code)


# ---------------------------------------------------------------------------
# Configuration and integer-cent pricing
# ---------------------------------------------------------------------------


def _env_text(name: str) -> str:
    return str(os.getenv(name) or "").strip()


def _env_decimal(name: str, default: str) -> Decimal:
    raw = _env_text(name) or default
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise NewsMutationError(f"invalid pricing configuration ({name})", status_code=500, code="PRICING_CONFIG_INVALID") from exc
    if not value.is_finite():
        raise NewsMutationError(f"invalid pricing configuration ({name})", status_code=500, code="PRICING_CONFIG_INVALID")
    return value


def _env_int(name: str, default: int, *, minimum: int = 1, maximum: int = 1_000_000) -> int:
    raw = _env_text(name)
    if not raw:
        return int(default)
    try:
        value = int(raw)
    except ValueError as exc:
        raise NewsMutationError(f"invalid configuration ({name})", status_code=500, code="PRICING_CONFIG_INVALID") from exc
    if value < minimum or value > maximum:
        raise NewsMutationError(f"invalid configuration ({name})", status_code=500, code="PRICING_CONFIG_INVALID")
    return value


def _env_seconds(name: str, default: float) -> float:
    raw = _env_text(name)
    if not raw:
        return float(default)
    try:
        value = float(raw)
    except ValueError as exc:
        raise NewsMutationError(f"invalid configuration ({name})", status_code=500, code="PRICING_CONFIG_INVALID") from exc
    if value != value or value <= 0:
        raise NewsMutationError(f"invalid configuration ({name})", status_code=500, code="PRICING_CONFIG_INVALID")
    return value


def _round_cents(value: Decimal) -> int:
    with localcontext() as ctx:
        ctx.prec = max(40, len(value.as_tuple().digits) + 8)
        return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class PricingPolicy:
    """Integer-cent cumulative pricing for one operation type."""

    op_type: str
    first_char_cash: Decimal
    growth_ratio: Decimal
    first_char_cents: int
    max_units: int
    max_total_units: int
    quote_ttl_seconds: float

    def cumulative_cents(self, units: int) -> int:
        units = int(units)
        if units <= 0 or self.first_char_cents <= 0:
            return 0
        if self.growth_ratio == 1:
            return self.first_char_cents * units
        # Exact integer arithmetic when the ratio is integral (the default
        # r=2 and any r=2,3,...): no context precision limit, no overflow.
        if self.growth_ratio == self.growth_ratio.to_integral_value():
            ratio_int = int(self.growth_ratio)
            denominator = ratio_int - 1
            numerator = ((ratio_int ** units) - 1) * self.first_char_cents
            quotient, remainder = divmod(numerator, denominator)
            if remainder * 2 >= denominator:
                quotient += 1  # round half up
            return quotient
        # Fractional ratios (e.g. 1.5): widen the decimal context so the
        # rounding to whole cents is exact for the configured unit counts.
        magnitude = max(1, self.growth_ratio.adjusted() + 1)
        with localcontext() as ctx:
            ctx.prec = max(40, units * magnitude + 40)
            numerator = (self.growth_ratio ** units) - 1
            raw = Decimal(self.first_char_cents) * numerator / (self.growth_ratio - 1)
            return _round_cents(raw)

    def cost_cents(self, units_before: int, units_after: int) -> int:
        before = max(0, int(units_before))
        after = max(before, int(units_after))
        return self.cumulative_cents(after) - self.cumulative_cents(before)

    def public(self) -> Dict[str, Any]:
        return {
            "version": _PRICING_VERSION,
            "op_type": self.op_type,
            "unit": "visible_edit_unit",
            "claim_panel_included": self.op_type == MUTATION_OP,
            "first_char_cash": float(self.first_char_cash),
            "growth_ratio": float(self.growth_ratio),
            "first_char_cents": int(self.first_char_cents),
            "formula": "round_half_up(p_cents*(r**n-1)/(r-1)); charge=F(n+k)-F(n)",
            "max_units": int(self.max_units),
            "max_total_units": int(self.max_total_units),
            "quote_ttl_seconds": float(self.quote_ttl_seconds),
        }


def _pricing_for(op_type: str) -> PricingPolicy:
    if op_type == INSPECTION_OP:
        first_raw = (
            _env_text("IF_NEWS_INSPECTION_FIRST_CHAR_CASH")
            or _env_text("IF_NEWS_MUTATION_FIRST_CHAR_CASH")
            or _env_text("IF_NEWS_MUTATE_CASH_PER_CHAR")
            or "1.0"
        )
        ratio_raw = (
            _env_text("IF_NEWS_INSPECTION_GROWTH_RATIO")
            or _env_text("IF_NEWS_MUTATION_GROWTH_RATIO")
            or "2.0"
        )
    else:
        first_raw = (
            _env_text("IF_NEWS_MUTATION_FIRST_CHAR_CASH")
            or _env_text("IF_NEWS_MUTATE_CASH_PER_CHAR")
            or "1.0"
        )
        ratio_raw = _env_text("IF_NEWS_MUTATION_GROWTH_RATIO") or "2.0"
    try:
        first_cash = Decimal(first_raw)
        ratio = Decimal(ratio_raw)
    except (InvalidOperation, ValueError) as exc:
        raise NewsMutationError("invalid pricing configuration", status_code=500, code="PRICING_CONFIG_INVALID") from exc
    if not first_cash.is_finite() or not ratio.is_finite() or first_cash < 0 or ratio < 1:
        raise NewsMutationError("invalid pricing configuration", status_code=500, code="PRICING_CONFIG_INVALID")
    first_cents = _round_cents(first_cash * Decimal(100))
    return PricingPolicy(
        op_type=op_type,
        first_char_cash=first_cash,
        growth_ratio=ratio,
        first_char_cents=first_cents,
        max_units=_env_int("IF_NEWS_MUTATION_MAX_UNITS", 4096),
        max_total_units=_env_int("IF_NEWS_MUTATION_MAX_TOTAL_UNITS", 8192),
        quote_ttl_seconds=_env_seconds("IF_NEWS_MUTATION_QUOTE_TTL_SECONDS", 120.0),
    )


def _max_text_units() -> int:
    return _env_int("IF_NEWS_MUTATION_MAX_TEXT_UNITS", 8192)


def _max_window_units() -> int:
    return _env_int("IF_NEWS_PATCH_MAX_WINDOW_UNITS", 32)


def _now_dt(now: datetime | str | None = None) -> datetime:
    if now is None:
        return economic_now()
    return parse_time_utc(now, name="now")


def _iso(value: datetime) -> str:
    dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        return parse_time_utc(value)
    except ValueError:
        return None


def _parse_budget(max_spend_cash: Any) -> Optional[Decimal]:
    """Client budget is only a ceiling; the server computes the actual charge."""
    if max_spend_cash is None:
        return None
    if isinstance(max_spend_cash, bool):
        raise NewsMutationError("invalid budget", code="INVALID_BUDGET")
    try:
        budget = Decimal(str(max_spend_cash))
    except (InvalidOperation, ValueError) as exc:
        raise NewsMutationError("invalid budget", code="INVALID_BUDGET") from exc
    if not budget.is_finite() or budget < 0:
        raise NewsMutationError("invalid budget", code="INVALID_BUDGET")
    return budget


def _check_budget(cost_cents: int, budget: Optional[Decimal]) -> None:
    if budget is None:
        return
    cost_cash = Decimal(int(cost_cents)) / Decimal(100)
    if cost_cash > budget:
        raise NewsMutationError(
            "budget below server quote; raise budget or edit fewer visible characters",
            code="BUDGET_EXCEEDED",
        )


def _cost_cash(cost_cents: int) -> float:
    return float(int(cost_cents)) / 100.0



def _expires_at(now: datetime, ttl_seconds: float) -> str:
    return _iso(now + timedelta(seconds=float(ttl_seconds)))
