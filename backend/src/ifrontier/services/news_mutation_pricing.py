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

Code defaults (design 24 section 1, first experimental round -- still
configurable through the existing environment variables):

* mutation: first visible unit ``0.10`` cash, cumulative growth ratio
  ``1.10`` (``IF_NEWS_MUTATION_FIRST_CHAR_CASH`` /
  ``IF_NEWS_MUTATION_GROWTH_RATIO``);
* inspection: first newly paid unit ``0.05`` cash, growth ratio ``1.08``
  (``IF_NEWS_INSPECTION_FIRST_CHAR_CASH`` /
  ``IF_NEWS_INSPECTION_GROWTH_RATIO``).  If the inspection-specific variables
  are unset, the historical fallback to the mutation variables is preserved;
  when neither is set the inspection defaults above apply.

Numeric safety boundaries
-------------------------
``PricingPolicy.cumulative_cents`` / ``cost_cents`` remain pure exact
calculators (arbitrary-precision integers, existing rounding), useful for the
formula table and regression tests.  The service never prices a quote or
charge through the pure calculator alone; it calls ``checked_cost_cents``:

* ``MAX_STORED_COST_CENTS = 2**63 - 1`` (SQLite signed 64-bit INTEGER max):
  the largest exact integer-cent amount that quote/version/inspection rows may
  store.  Any cumulative price above it is refused with a ``PRICE_OUT_OF_RANGE``
  business error before SQLite or float conversion.  The historical old-rate
  (p=1, r=2) 56-unit quote fits (7,205,759,403,792,793,500 cents); 57 units
  (14,411,518,807,585,587,000 cents) is refused here instead of overflowing at
  bind time.
* ``MAX_CHARGEABLE_COST_CENTS = 2**53 - 1`` (largest integer exactly
  representable in IEEE-754 double / JavaScript): the largest cumulative
  integer-cent amount that may be *charged* through the float ledger and JSON
  clients without silently losing cents.  A quote between the two bounds is a
  valid exact integer-cent quote (old 56 units is storable for the boundary
  regression), but ``chargeable`` is false and commit/inspection charge refuses
  it with ``PRICE_LEDGER_PRECISION`` before consuming the quote, charging,
  writing progress or creating a version.  New-default quotes up to ~337
  mutation units / ~423 inspection units are chargeable; realistic first-round
  play is far below either bound.
* Free direct comparisons and replays of an already purchased inspection are
  not new charges and therefore bypass both cost bounds (and the cumulative
  unit cap) even if configuration changed; a replay must remain available.

Quote/pricing snapshot binding
------------------------------
The quote row stores ``pricing_json`` = canonical ``PricingPolicy.public()``
snapshot, which includes ``version`` (``cumulative-cents-v3``), ``op_type``,
rates, units limits, TTL and both numeric bounds.  Commit compares the current
snapshot byte-for-byte with the quoted one and rejects a mismatch with
``QUOTE_STALE`` ("pricing configuration changed; re-quote required").  Changing
any pricing env setting therefore invalidates in-flight quotes rather than
silently re-pricing them.  Historical version metadata, progress counters and
already paid ledger entries are never recomputed when configuration changes;
new edits continue from the stored unit count under the current policy.  Old
rooms/saves are not migrated automatically: existing stored amounts/units
stay as recorded, operators who need the old schedule for new edits must pin
the old environment values before serving that room; in-flight old quotes must
be re-quoted under the new snapshot.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException, InvalidOperation, ROUND_HALF_UP, localcontext
from typing import Any, Dict, Optional

from ifrontier.infra.sqlite.news_mutation import (
    OP_INSPECT,
    OP_MUTATE,
    SQLITE_INT_MAX,
)
from ifrontier.services.game_time import economic_now, parse_time_utc

MUTATION_OP = OP_MUTATE
INSPECTION_OP = OP_INSPECT
_BROADCAST_EVENT_TYPES = ("news.broadcasted", "EventType.NEWS_BROADCASTED")
_PRICING_VERSION = "cumulative-cents-v3"
_GENERIC_PARENT_ERROR = "parent variant not found"
_GENERIC_VARIANT_ERROR = "variant not accessible"
_GENERIC_QUOTE_ERROR = "quote does not match submitted content; re-quote required"
_GENERIC_STALE_QUOTE = "quote stale; re-quote required"
_GENERIC_PRICING_STALE = "pricing configuration changed; re-quote required"

# Numeric boundaries (see module docstring).
MAX_STORED_COST_CENTS = int(SQLITE_INT_MAX)  # 9_223_372_036_854_775_807
MAX_CHARGEABLE_COST_CENTS = (1 << 53) - 1  # 9_007_199_254_740_991
MAX_GROWTH_RATIO = Decimal("1000")
MAX_QUOTE_TTL_SECONDS = 366.0 * 24.0 * 3600.0

DEFAULT_MUTATION_FIRST_CHAR_CASH = "0.10"
DEFAULT_MUTATION_GROWTH_RATIO = "1.10"
DEFAULT_INSPECTION_FIRST_CHAR_CASH = "0.05"
DEFAULT_INSPECTION_GROWTH_RATIO = "1.08"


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


def _env_seconds(
    name: str, default: float, *, maximum: Optional[float] = None
) -> float:
    raw = _env_text(name)
    if not raw:
        return float(default)
    try:
        value = float(raw)
    except ValueError as exc:
        raise NewsMutationError(f"invalid configuration ({name})", status_code=500, code="PRICING_CONFIG_INVALID") from exc
    if not math.isfinite(value) or value <= 0 or (maximum is not None and value > float(maximum)):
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
        """Pure exact cumulative price F(units) in integer cents.

        Deliberately unbounded arbitrary precision; service paths must use
        ``checked_cost_cents`` so out-of-range amounts never reach storage,
        float conversion or the ledger.
        """
        units = int(units)
        if units <= 0 or self.first_char_cents <= 0:
            return 0
        if self.growth_ratio == 1:
            return self.first_char_cents * units
        # Exact integer arithmetic when the ratio is integral (e.g. r=2):
        # no context precision limit, no overflow.
        if self.growth_ratio == self.growth_ratio.to_integral_value():
            ratio_int = int(self.growth_ratio)
            denominator = ratio_int - 1
            numerator = ((ratio_int ** units) - 1) * self.first_char_cents
            quotient, remainder = divmod(numerator, denominator)
            if remainder * 2 >= denominator:
                quotient += 1  # round half up
            return quotient
        # Fractional ratios (e.g. 1.10/1.08): widen the decimal context so the
        # rounding to whole cents is exact for the configured unit counts.
        magnitude = max(1, self.growth_ratio.adjusted() + 1)
        with localcontext() as ctx:
            ctx.prec = max(40, units * magnitude + 40)
            numerator = (self.growth_ratio ** units) - 1
            raw = Decimal(self.first_char_cents) * numerator / (self.growth_ratio - 1)
            return _round_cents(raw)

    def cost_cents(self, units_before: int, units_after: int) -> int:
        """Pure exact incremental charge F(after) - F(before) (unbounded)."""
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
            "max_stored_cost_cents": int(MAX_STORED_COST_CENTS),
            "max_chargeable_cost_cents": int(MAX_CHARGEABLE_COST_CENTS),
        }


def pricing_snapshot(policy: PricingPolicy) -> str:
    """Canonical pricing snapshot stored on quotes and compared at commit."""
    return json.dumps(policy.public(), ensure_ascii=False, sort_keys=True)


def _resolve_pricing_raw(op_type: str) -> tuple[str, str]:
    if op_type == INSPECTION_OP:
        first_raw = (
            _env_text("IF_NEWS_INSPECTION_FIRST_CHAR_CASH")
            or _env_text("IF_NEWS_MUTATION_FIRST_CHAR_CASH")
            or _env_text("IF_NEWS_MUTATE_CASH_PER_CHAR")
            or DEFAULT_INSPECTION_FIRST_CHAR_CASH
        )
        ratio_raw = (
            _env_text("IF_NEWS_INSPECTION_GROWTH_RATIO")
            or _env_text("IF_NEWS_MUTATION_GROWTH_RATIO")
            or DEFAULT_INSPECTION_GROWTH_RATIO
        )
    else:
        first_raw = (
            _env_text("IF_NEWS_MUTATION_FIRST_CHAR_CASH")
            or _env_text("IF_NEWS_MUTATE_CASH_PER_CHAR")
            or DEFAULT_MUTATION_FIRST_CHAR_CASH
        )
        ratio_raw = _env_text("IF_NEWS_MUTATION_GROWTH_RATIO") or DEFAULT_MUTATION_GROWTH_RATIO
    return first_raw, ratio_raw


def _pricing_for(op_type: str) -> PricingPolicy:
    first_raw, ratio_raw = _resolve_pricing_raw(op_type)
    try:
        first_cash = Decimal(first_raw)
        ratio = Decimal(ratio_raw)
    except (InvalidOperation, ValueError) as exc:
        raise NewsMutationError("invalid pricing configuration", status_code=500, code="PRICING_CONFIG_INVALID") from exc
    if not first_cash.is_finite() or not ratio.is_finite():
        raise NewsMutationError("invalid pricing configuration", status_code=500, code="PRICING_CONFIG_INVALID")
    if first_cash < 0 or ratio < 1:
        raise NewsMutationError("invalid pricing configuration", status_code=500, code="PRICING_CONFIG_INVALID")
    if ratio > MAX_GROWTH_RATIO:
        raise NewsMutationError(
            f"invalid pricing configuration (growth ratio above {MAX_GROWTH_RATIO})",
            status_code=500,
            code="PRICING_CONFIG_INVALID",
        )
    # Keep both public floats JSON-finite and the first unit storable.
    first_limit_cash = Decimal(MAX_STORED_COST_CENTS) / Decimal(100)
    if first_cash > first_limit_cash:
        raise NewsMutationError("invalid pricing configuration (first unit above storage range)", status_code=500, code="PRICING_CONFIG_INVALID")
    try:
        if not math.isfinite(float(first_cash)) or not math.isfinite(float(ratio)):
            raise ValueError("non-finite public float")
    except (OverflowError, ValueError) as exc:
        raise NewsMutationError("invalid pricing configuration", status_code=500, code="PRICING_CONFIG_INVALID") from exc
    first_cents = _round_cents(first_cash * Decimal(100))
    if first_cents < 0 or first_cents > MAX_STORED_COST_CENTS:
        raise NewsMutationError("invalid pricing configuration", status_code=500, code="PRICING_CONFIG_INVALID")
    return PricingPolicy(
        op_type=op_type,
        first_char_cash=first_cash,
        growth_ratio=ratio,
        first_char_cents=first_cents,
        max_units=_env_int("IF_NEWS_MUTATION_MAX_UNITS", 4096),
        max_total_units=_env_int("IF_NEWS_MUTATION_MAX_TOTAL_UNITS", 8192),
        quote_ttl_seconds=_env_seconds(
            "IF_NEWS_MUTATION_QUOTE_TTL_SECONDS", 120.0, maximum=MAX_QUOTE_TTL_SECONDS
        ),
    )


# ---------------------------------------------------------------------------
# Checked pricing (the only path services may price quotes/charges through)
# ---------------------------------------------------------------------------


def _approx_cumulative_cents(policy: PricingPolicy, units: int) -> Optional[Decimal]:
    """Fast 50-digit estimate of F(units), or None when far out of range.

    Used only as an early overflow guard before the pure exact calculator; the
    exact value is always checked against the bound before being accepted.
    """
    if units <= 0 or policy.first_char_cents <= 0:
        return Decimal(0)
    ratio = policy.growth_ratio
    if ratio == 1:
        return Decimal(policy.first_char_cents * int(units))
    with localcontext() as ctx:
        ctx.prec = 50
        try:
            power = ratio ** int(units)
            return Decimal(policy.first_char_cents) * (power - 1) / (ratio - 1)
        except (DecimalException, OverflowError, ValueError):
            return None


def _bounded_cumulative_cents(
    policy: PricingPolicy, units: int, limit_cents: int
) -> Optional[int]:
    """Exact F(units) when it fits ``limit_cents``; ``None`` when it exceeds it.

    Rejects far-out-of-range values from the bounded estimate before invoking
    the pure exact calculator, so extreme configurations/unit counts never
    trigger huge exponentiation.
    """
    units = int(units)
    if units <= 0 or policy.first_char_cents <= 0:
        return 0
    approx = _approx_cumulative_cents(policy, units)
    if approx is None:
        return None
    limit_dec = Decimal(int(limit_cents))
    margin = limit_dec + max(Decimal(1000), limit_dec / Decimal(1_000_000))
    if approx > margin:
        return None
    exact = policy.cumulative_cents(units)
    if exact > int(limit_cents):
        return None
    return int(exact)


def checked_cost_cents(
    policy: PricingPolicy,
    units_before: int,
    units_after: int,
    *,
    for_charge: bool = False,
) -> Dict[str, Any]:
    """Price an incremental edit with hard numeric-safety guards.

    Returns ``cost_cents``, ``cumulative_after_cents``, ``chargeable`` and the
    limit metadata.  ``for_charge=False`` (quote/display) accepts cumulative
    amounts up to ``MAX_STORED_COST_CENTS``; ``for_charge=True`` (commit/charge)
    additionally requires fitting ``MAX_CHARGEABLE_COST_CENTS``.  A zero-unit
    call (free compare / replay) never touches the bounds.
    """
    try:
        before = int(units_before)
        after = int(units_after)
    except (TypeError, ValueError, OverflowError) as exc:
        raise NewsMutationError("invalid cumulative unit range", code="INVALID_UNITS") from exc
    if before < 0 or after < before:
        raise NewsMutationError("invalid cumulative unit range", code="INVALID_UNITS")
    base: Dict[str, Any] = {
        "units_before": before,
        "units_after": after,
        "stored_limit_cents": int(MAX_STORED_COST_CENTS),
        "charge_limit_cents": int(MAX_CHARGEABLE_COST_CENTS),
    }
    if after == before:
        return {
            **base,
            "cost_cents": 0,
            "cumulative_after_cents": 0,
            "chargeable": True,
        }
    if after > int(policy.max_total_units):
        raise NewsMutationError("cumulative edit limit reached for this file", code="CUMULATIVE_LIMIT")
    cumulative_after = _bounded_cumulative_cents(policy, after, MAX_STORED_COST_CENTS)
    if cumulative_after is None:
        raise NewsMutationError(
            "quoted cost exceeds supported integer-cent range "
            f"({MAX_STORED_COST_CENTS} cents); edit fewer visible units",
            code="PRICE_OUT_OF_RANGE",
        )
    chargeable = cumulative_after <= MAX_CHARGEABLE_COST_CENTS
    if for_charge and not chargeable:
        raise NewsMutationError(
            "charge exceeds exact ledger precision "
            f"({MAX_CHARGEABLE_COST_CENTS} cents); edit fewer visible units",
            code="PRICE_LEDGER_PRECISION",
        )
    cumulative_before = (
        0 if before <= 0 else _bounded_cumulative_cents(policy, before, MAX_STORED_COST_CENTS)
    )
    if cumulative_before is None or cumulative_before > cumulative_after:
        raise NewsMutationError(
            "invalid cumulative pricing state", status_code=409, code="PRICE_STATE_INVALID"
        )
    cost_cents = int(cumulative_after) - int(cumulative_before)
    return {
        **base,
        "cost_cents": int(cost_cents),
        "cumulative_after_cents": int(cumulative_after),
        "chargeable": bool(chargeable),
    }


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
    if budget > Decimal(MAX_STORED_COST_CENTS) / Decimal(100):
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
    """Display conversion; charging uses ``_ledger_cash`` after the bound check."""
    return float(int(cost_cents)) / 100.0


def _ledger_cash(cost_cents: int) -> float:
    """Checked integer-cents -> float cash for an actual ledger charge.

    Only values within the float-exact integer range may be charged, so the
    ledger never silently loses cents; the amount is finite and non-negative.
    """
    cents = int(cost_cents)
    if cents < 0 or cents > MAX_CHARGEABLE_COST_CENTS:
        raise NewsMutationError(
            "charge exceeds exact ledger precision "
            f"({MAX_CHARGEABLE_COST_CENTS} cents); edit fewer visible units",
            code="PRICE_LEDGER_PRECISION",
        )
    amount = float(cents) / 100.0
    if not math.isfinite(amount) or amount < 0:
        raise NewsMutationError("charge amount is not finite", code="PRICE_OUT_OF_RANGE")
    return amount


def _expires_at(now: datetime, ttl_seconds: float) -> str:
    return _iso(now + timedelta(seconds=float(ttl_seconds)))
