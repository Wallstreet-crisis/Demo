"""Read-only market references built from real matched trades.

The matching engine and the ``market_trades`` table are the only price
authority.  This module never writes a trade, never changes a price and never
turns a price direction into an operating judgement; a public report may cite
the real prints with time and event identity, leaving any divergence with the
operating facts unresolved.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from ifrontier.infra.sqlite import market as market_db
from ifrontier.services.game_time import economic_now
from ifrontier.services.world_facts import (
    WorldFactValidationError,
    _canonical,
    _iso,
    _normalize_symbol,
    _parse_stored,
    _resolve_now,
)


def build_market_reference(
    symbol: str,
    *,
    as_of: datetime | str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Describe real matched trades as a read-only reference at ``as_of``.

    Reads ``market_trades`` only.  It never writes a trade, never adjusts a
    price and never converts a price direction into an operating judgement.
    """
    sym = _normalize_symbol(symbol)
    cutoff = _resolve_now(as_of) if as_of is not None else economic_now()
    try:
        prints = market_db.list_trades(symbol=sym, limit=1000)
    except sqlite3.OperationalError:
        prints = []
    filtered = []
    for trade in prints:
        occurred = _parse_stored(trade.occurred_at)
        if occurred is not None and occurred <= cutoff:
            filtered.append(trade)
    # list_trades is newest-first; reverse to chronological order.
    filtered.reverse()
    recent = filtered[-max(1, int(limit)) :]
    last = filtered[-1] if filtered else None
    previous = filtered[-2] if len(filtered) >= 2 else None
    change_pct = None
    if last is not None and previous is not None and previous.price > 0:
        change_pct = (float(last.price) - float(previous.price)) / float(previous.price)
    return {
        "symbol": sym,
        "source": "market_trades",
        "authority": "matching_engine",
        "read_only": True,
        "reference_only": True,
        "operating_inference": "NONE",
        "as_of": _iso(cutoff),
        "has_trades": last is not None,
        "trade_count": len(filtered),
        "last_price": float(last.price) if last is not None else None,
        "last_trade_at": str(last.occurred_at) if last is not None else None,
        "last_trade_event_id": str(last.event_id) if last is not None else None,
        "previous_price": float(previous.price) if previous is not None else None,
        "previous_trade_at": str(previous.occurred_at) if previous is not None else None,
        "previous_trade_event_id": str(previous.event_id) if previous is not None else None,
        "change_pct": float(change_pct) if change_pct is not None else None,
        "change_basis": "previous_matched_trade" if previous is not None else None,
        "trades": [
            {
                "event_id": str(trade.event_id),
                "price": float(trade.price),
                "quantity": float(trade.quantity),
                "occurred_at": str(trade.occurred_at),
            }
            for trade in recent
        ],
        "note": (
            "Read-only reference to real matched trades. Price movement is not "
            "evidence of operating condition and sentiment is not asserted as fact."
        ),
    }


def describe_market_reference(reference: Mapping[str, Any] | None) -> str:
    """Render a neutral factual sentence from a market reference."""
    if not isinstance(reference, Mapping) or not reference:
        return ""
    symbol = str(reference.get("symbol") or "symbol")
    if not reference.get("has_trades") or reference.get("last_price") is None:
        return (
            f"Market reference (read-only, source: {reference.get('source', 'market_trades')}): "
            f"no matched trades were available for {symbol} at the stated time; "
            "no operating inference is drawn."
        )
    parts = [
        f"Market reference (read-only, source: {reference.get('source', 'market_trades')}, "
        f"authority: {reference.get('authority', 'matching_engine')}): "
        f"{symbol} last matched price {float(reference['last_price']):g} at "
        f"{reference.get('last_trade_at')} (trade {reference.get('last_trade_event_id')})"
    ]
    if reference.get("previous_price") is not None:
        parts.append(
            f"previous matched price {float(reference['previous_price']):g} at "
            f"{reference.get('previous_trade_at')} "
            f"(trade {reference.get('previous_trade_event_id')})"
        )
    if reference.get("change_pct") is not None:
        parts.append(
            f"change vs previous matched trade {float(reference['change_pct']):+.2%}"
        )
    parts.append(
        "Price data is a factual reference only; no operating inference is drawn and "
        "no divergence with operating facts is resolved"
    )
    return "; ".join(parts) + "."


def _normalize_market_reference(reference: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(reference, Mapping):
        raise WorldFactValidationError("market_reference must be a mapping")
    data = dict(reference)
    if data.get("read_only") is not True and data.get("reference_only") is not True:
        raise WorldFactValidationError(
            "market_reference must be marked read_only/reference_only"
        )
    if not str(data.get("source") or "").strip():
        raise WorldFactValidationError("market_reference.source is required")
    if not str(data.get("symbol") or "").strip():
        raise WorldFactValidationError("market_reference.symbol is required")
    data.setdefault("authority", "matching_engine")
    data.setdefault("read_only", True)
    data.setdefault("reference_only", True)
    data.setdefault("operating_inference", "NONE")
    return json.loads(_canonical(data, name="market_reference"))
