"""M3 cash suppression: budgets, exact/source scope, pre-send hook, expiry.

Design basis: 设计 25 §5, 设计 27 §3.5.  A suppression is bought by a player
with readable access to a VERSION or its SOURCE (root card).  It can only stop
opportunities that have not been sent yet:

* active promotion batches consult :func:`pre_send_check` before each send;
* viral-flow natural forwards consult the same hook before their send (MANUAL
  private sharing is never suppressible);
* delivered copies, orders/trades, facts, contracts, registrations and
  inspections are never touched by this module.

Budget rules: exact-version budgets are consumed before source-scope budgets;
every opportunity is decided/charged at most once (unique dedupe key + stored
decision); promotion opportunities pay the promotion's price, natural
opportunities pay the suppression's accepted unit price; no matching budget
means the opportunity is allowed.  A blocked active promotion also pays the
disclosed channel fee ratio (``IF_NEWS_SUPPRESSION_BLOCKED_PROMO_FEE_RATIO``,
default 0.25; 1.00 is the experiment arm).  Unused budget is refunded at expiry
through a ``NEWS_ECONOMY_RELEASE`` time task (plus lazy release fallback).
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR, ROUND_HALF_UP
from typing import Any, Dict, List, Mapping, Optional, Tuple
from uuid import uuid4

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_economy as econ_db
from ifrontier.infra.sqlite.db import get_connection, is_transaction_active, room_id_var, transaction
from ifrontier.infra.sqlite.news_economy import (
    LEDGER_EVENT_PREFIX,
    NewsEconomyError,
    SYSTEM_PROMO_ESCROW,
    SYSTEM_REVENUE,
    SYSTEM_SUPPRESSION_ESCROW,
)
from ifrontier.services.game_time import economic_now, parse_time_utc
from ifrontier.services.news_access import can_read_variant, is_trusted_system_actor

PRICE_ENV = "IF_NEWS_PROMOTION_PRICE_PER_DELIVERY"
FEE_RATIO_ENV = "IF_NEWS_SUPPRESSION_BLOCKED_PROMO_FEE_RATIO"
SUPPRESSION_TTL_ENV = "IF_NEWS_SUPPRESSION_DEFAULT_TTL_SECONDS"
SUPPRESSION_MAX_TTL_ENV = "IF_NEWS_SUPPRESSION_MAX_TTL_SECONDS"
QUOTE_TTL_ENV = "IF_NEWS_ECONOMY_QUOTE_TTL_SECONDS"
DEFAULT_PRICE_CASH = Decimal("5")
DEFAULT_FEE_RATIO = Decimal("0.25")
DEFAULT_SUPPRESSION_TTL_SECONDS = 120.0
DEFAULT_SUPPRESSION_MAX_TTL_SECONDS = 86400.0
DEFAULT_QUOTE_TTL_SECONDS = 60.0
PRICING_VERSION = "news-economy-v1"


def _config_error(message: str) -> NewsEconomyError:
    return NewsEconomyError(f"invalid economy configuration ({message})", status_code=500, code="ECONOMY_CONFIG_INVALID")


def _env_decimal(name: str, default: Decimal) -> Decimal:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise _config_error(name) from exc
    if not value.is_finite():
        raise _config_error(name)
    return value


def _env_seconds(name: str, default: float, *, maximum: Optional[float] = None) -> float:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        value = float(default)
    else:
        try:
            value = float(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise _config_error(name) from exc
    if not (value > 0) or value != value or value in (float("inf"), float("-inf")):
        raise _config_error(name)
    if maximum is not None and value > maximum:
        raise _config_error(name)
    return value


def promotion_price_cents() -> int:
    """Current flat per-delivery price in integer cents (default 500 = 5 cash)."""
    cash = _env_decimal(PRICE_ENV, DEFAULT_PRICE_CASH)
    if cash < 0:
        raise _config_error(PRICE_ENV)
    cents = int((cash * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if cents <= 0 or cents > 100_000_000:
        raise _config_error(PRICE_ENV)
    return cents


def blocked_promo_fee_ratio() -> Decimal:
    ratio = _env_decimal(FEE_RATIO_ENV, DEFAULT_FEE_RATIO)
    if ratio < 0 or ratio > 1:
        raise _config_error(FEE_RATIO_ENV)
    return ratio


def economy_pricing_snapshot() -> Dict[str, Any]:
    price = promotion_price_cents()
    ratio = blocked_promo_fee_ratio()
    return {
        "version": PRICING_VERSION,
        "price_per_delivery_cash": price / 100.0,
        "price_per_delivery_cents": price,
        "depth_surcharge": False,
        "blocked_promo_fee_ratio": float(ratio),
        "legacy_baseline": {
            "route": "/news/propagate",
            "cash_per_delivery": 500.0,
            "mutation_mult": 1.0,
            "depth_surcharge": True,
        },
        "suppression_ttl_default_seconds": _env_seconds(
            SUPPRESSION_TTL_ENV, DEFAULT_SUPPRESSION_TTL_SECONDS
        ),
        "suppression_max_ttl_seconds": _env_seconds(
            SUPPRESSION_MAX_TTL_ENV, DEFAULT_SUPPRESSION_MAX_TTL_SECONDS
        ),
    }


def _cash_to_cents(value: Any, *, mode: str = "floor") -> int:
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise NewsEconomyError("invalid cash amount", code="INVALID_BUDGET") from exc
    if not amount.is_finite() or amount < 0:
        raise NewsEconomyError("invalid cash amount", code="INVALID_BUDGET")
    raw = amount * Decimal(100)
    if mode == "floor":
        return int(raw.to_integral_value(rounding=ROUND_FLOOR))
    return int(raw.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _cents_cash(cents: int) -> float:
    return int(cents) / 100.0


def _resolve_now(now: Any = None) -> datetime:
    if now is None:
        return economic_now()
    return parse_time_utc(now, name="now")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _canonical_hash(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _actor(actor_id: Any) -> str:
    actor = str(actor_id or "").strip().lower()
    if not actor:
        raise NewsEconomyError("actor is required", status_code=400, code="ACTOR_REQUIRED")
    if is_trusted_system_actor(actor) or actor.startswith("system:"):
        raise NewsEconomyError("player actor required", status_code=403, code="PLAYER_ACTOR_REQUIRED")
    return actor


def _ensure_ready() -> None:
    if is_transaction_active():
        return
    econ_db.ensure_schema()
    econ_db.ensure_system_accounts()


def _quote_ttl_seconds() -> float:
    return _env_seconds(QUOTE_TTL_ENV, DEFAULT_QUOTE_TTL_SECONDS, maximum=3600.0)


def _expiry(
    now_dt: datetime,
    *,
    ttl_seconds: Optional[Any] = None,
    expires_at: Optional[Any] = None,
) -> Tuple[datetime, str, float]:
    max_ttl = _env_seconds(SUPPRESSION_MAX_TTL_ENV, DEFAULT_SUPPRESSION_MAX_TTL_SECONDS)
    default_ttl = _env_seconds(SUPPRESSION_TTL_ENV, DEFAULT_SUPPRESSION_TTL_SECONDS, maximum=max_ttl)
    if expires_at is not None and str(expires_at).strip() != "":
        try:
            expiry = parse_time_utc(expires_at, name="expires_at")
        except ValueError as exc:
            raise NewsEconomyError("invalid expires_at", code="INVALID_EXPIRY") from exc
        if expiry <= now_dt:
            raise NewsEconomyError("expires_at must be in the future", code="INVALID_EXPIRY")
        if expiry > now_dt + timedelta(seconds=max_ttl):
            raise NewsEconomyError("expires_at exceeds maximum suppression window", code="INVALID_EXPIRY")
        mode = "absolute"
        ttl = (expiry - now_dt).total_seconds()
        return expiry, mode, float(ttl)
    if ttl_seconds is not None and str(ttl_seconds).strip() != "":
        try:
            ttl = float(ttl_seconds)
        except (TypeError, ValueError) as exc:
            raise NewsEconomyError("invalid ttl_seconds", code="INVALID_EXPIRY") from exc
        if not (ttl > 0) or ttl != ttl or ttl in (float("inf"), float("-inf")):
            raise NewsEconomyError("ttl_seconds must be positive", code="INVALID_EXPIRY")
        if ttl > max_ttl:
            raise NewsEconomyError("ttl_seconds exceeds maximum suppression window", code="INVALID_EXPIRY")
        return now_dt + timedelta(seconds=ttl), "ttl", ttl
    return now_dt + timedelta(seconds=default_ttl), "ttl", float(default_ttl)


def _readable_variant(actor: str, variant_id: Any) -> Dict[str, Any]:
    raw = str(variant_id or "").strip()
    if not raw:
        raise NewsEconomyError("variant not accessible", status_code=404, code="VARIANT_NOT_ACCESSIBLE")
    try:
        variant = news_db.get_variant(raw)
    except Exception:
        variant = None
    # Same generic answer for missing and unreadable identifiers: no existence
    # or hidden-branch oracle.
    if variant is None or not can_read_variant(actor, variant):
        raise NewsEconomyError("variant not accessible", status_code=404, code="VARIANT_NOT_ACCESSIBLE")
    return variant


def _resolve_scope(
    buyer: str,
    *,
    scope: Optional[str],
    target_variant_id: Optional[str],
    source_group: Optional[str],
) -> Tuple[str, Optional[str], str]:
    normalized = str(scope or "").strip().upper()
    if normalized not in {"", "VERSION", "SOURCE"}:
        raise NewsEconomyError("invalid suppression scope", code="INVALID_SCOPE")
    target = str(target_variant_id or "").strip() or None
    group_in = str(source_group or "").strip() or None
    if not normalized:
        normalized = "VERSION" if target else "SOURCE"
    if normalized == "VERSION":
        if not target:
            raise NewsEconomyError("target_variant_id is required for VERSION scope", code="INVALID_SCOPE")
        variant = _readable_variant(buyer, target)
        card_id = str(variant.get("card_id") or "")
        if group_in and group_in != card_id:
            raise NewsEconomyError("suppression scope mismatch", code="INVALID_SCOPE")
        if not card_id:
            raise NewsEconomyError("variant not accessible", status_code=404, code="VARIANT_NOT_ACCESSIBLE")
        return "VERSION", target, card_id
    # SOURCE scope
    if target:
        variant = _readable_variant(buyer, target)
        card_id = str(variant.get("card_id") or "")
        if group_in and group_in != card_id:
            raise NewsEconomyError("suppression scope mismatch", code="INVALID_SCOPE")
        if not card_id:
            raise NewsEconomyError("variant not accessible", status_code=404, code="VARIANT_NOT_ACCESSIBLE")
        return "SOURCE", None, card_id
    if not group_in:
        raise NewsEconomyError("target_variant_id or source_group is required", code="INVALID_SCOPE")
    rows = get_connection().execute(
        "SELECT * FROM news WHERE card_id = ? LIMIT 50", (group_in,)
    ).fetchall()
    rows = [dict(r) for r in rows]
    if not rows or not any(can_read_variant(buyer, row) for row in rows):
        raise NewsEconomyError("variant not accessible", status_code=404, code="VARIANT_NOT_ACCESSIBLE")
    return "SOURCE", None, group_in


def _budget_cents(budget_cash: Any) -> int:
    if budget_cash is None or str(budget_cash).strip() == "":
        raise NewsEconomyError("budget_cash is required", code="INVALID_BUDGET")
    try:
        cash = Decimal(str(budget_cash))
    except (InvalidOperation, ValueError) as exc:
        raise NewsEconomyError("invalid budget_cash", code="INVALID_BUDGET") from exc
    if not cash.is_finite() or cash <= 0:
        raise NewsEconomyError("budget_cash must be positive", code="INVALID_BUDGET")
    cents = int((cash * Decimal(100)).to_integral_value(rounding=ROUND_FLOOR))
    if cents <= 0 or cents > 9_000_000_000_000_000:
        raise NewsEconomyError("invalid budget_cash", code="INVALID_BUDGET")
    return cents


def _suppression_public(row: Mapping[str, Any], *, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
    reserved = int(row.get("reserved_cents") or 0)
    spent = int(row.get("spent_cents") or 0)
    refunded = int(row.get("refunded_cents") or 0)
    remaining = max(0, reserved - spent - refunded)
    return {
        "suppression_id": str(row["suppression_id"]),
        "buyer_id": str(row["buyer_id"]),
        "kind": "SUPPRESSION",
        "scope": str(row["scope"]),
        "target_variant_id": row.get("target_variant_id"),
        "source_group": str(row["source_group"]),
        "unit_price_cash": _cents_cash(int(row["unit_price_cents"])),
        "unit_price_cents": int(row["unit_price_cents"]),
        "budget_cash": _cents_cash(reserved),
        "reserved_cash": _cents_cash(reserved),
        "reserved_cents": reserved,
        "spent_cash": _cents_cash(spent),
        "spent_cents": spent,
        "refunded_cash": _cents_cash(refunded),
        "refunded_cents": refunded,
        "remaining_cash": _cents_cash(remaining),
        "remaining_cents": remaining,
        "max_blocks_estimate": reserved // int(row["unit_price_cents"]) if int(row["unit_price_cents"]) else 0,
        "blocked_count": int(row.get("blocked_count") or 0),
        "status": str(row["status"]),
        "expires_at": str(row["expires_at"]),
        "accepted_at": str(row["accepted_at"]),
        "released_at": row.get("released_at"),
        "pricing": json.loads(row["pricing_json"]) if row.get("pricing_json") else {},
        "depth_surcharge": False,
    }


def _load_suppression_public(suppression_id: str) -> Optional[Dict[str, Any]]:
    row = econ_db.get_suppression_row(suppression_id)
    if row is None:
        return None
    count = int(
        get_connection().execute(
            "SELECT COUNT(*) FROM news_economy_decisions WHERE suppression_id = ? AND suppressed = 1",
            (str(suppression_id),),
        ).fetchone()[0]
    )
    row = {**row, "blocked_count": count}
    return _suppression_public(row)


def quote_suppression(
    buyer_id: str,
    *,
    scope: Optional[str] = None,
    target_variant_id: Optional[str] = None,
    source_group: Optional[str] = None,
    budget_cash: Any = None,
    ttl_seconds: Optional[Any] = None,
    expires_at: Optional[Any] = None,
    now: Any = None,
    request_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate target/budget/window and return a non-reserving quote."""
    _ensure_ready()
    now_dt = _resolve_now(now)
    buyer = _actor(buyer_id)
    scope_i, target, group = _resolve_scope(
        buyer, scope=scope, target_variant_id=target_variant_id, source_group=source_group
    )
    budget = _budget_cents(budget_cash)
    expiry, expiry_mode, ttl = _expiry(now_dt, ttl_seconds=ttl_seconds, expires_at=expires_at)
    price = promotion_price_cents()
    pricing = economy_pricing_snapshot()
    quote_id = f"neq_{uuid4().hex}"
    created = _iso(now_dt)
    payload_hash = _canonical_hash(
        {
            "kind": "SUPPRESSION",
            "buyer_id": buyer,
            "scope": scope_i,
            "target_variant_id": target,
            "source_group": group,
            "budget_cents": budget,
            "expiry_mode": expiry_mode,
            "ttl_seconds": ttl if expiry_mode == "ttl" else None,
            "expires_at": _iso(expiry) if expiry_mode == "absolute" else None,
        }
    )
    quote_expires = now_dt + timedelta(seconds=_quote_ttl_seconds())
    result: Dict[str, Any] = {
        "quote_id": quote_id,
        "kind": "SUPPRESSION",
        "buyer_id": buyer,
        "scope": scope_i,
        "target_variant_id": target,
        "source_group": group,
        "budget_cash": _cents_cash(budget),
        "reserved_cash": _cents_cash(budget),
        "reserved_cents": budget,
        "unit_price_cash": _cents_cash(price),
        "unit_price_cents": price,
        "max_blocks": budget // price,
        "expires_at": _iso(expiry),
        "quote_expires_at": _iso(quote_expires),
        "status": "QUOTED",
        "pricing": pricing,
        "depth_surcharge": False,
        "created_at": created,
    }
    econ_db.insert_quote(
        quote_id=quote_id,
        kind="SUPPRESSION",
        actor_id=buyer,
        payload_hash=payload_hash,
        request_key=request_key,
        result=result,
        pricing=pricing,
        created_at=created,
        expires_at=_iso(quote_expires),
    )
    if not is_transaction_active():
        get_connection().commit()
    return result


def _enqueue_release_task(*, suppression_id: str, buyer: str, due_at: str, now_iso: str) -> Optional[str]:
    """Best-effort enqueue of NEWS_ECONOMY_RELEASE via time-core's queue."""
    try:
        from ifrontier.services import news_time as news_time_service
    except Exception:
        return None
    enqueue = getattr(news_time_service, "enqueue_task", None)
    if enqueue is None:
        return None
    ensure = getattr(news_time_service, "ensure_schema", None)
    if ensure is None:
        try:
            from ifrontier.infra.sqlite import news_time as time_db

            ensure = getattr(time_db, "ensure_schema", None)
        except Exception:
            ensure = None
    if ensure is not None:
        try:
            ensure()
        except Exception:
            pass
    task, _created = enqueue(
        kind="NEWS_ECONOMY_RELEASE",
        dedupe_key=f"news_economy_release:suppression:{suppression_id}",
        payload={"kind": "suppression", "id": suppression_id, "release_at": due_at},
        due_at=due_at,
        actor_id=buyer,
        correlation_id=suppression_id,
        now=now_iso,
    )
    return str(task.get("task_id")) if isinstance(task, Mapping) and task.get("task_id") else (
        str(getattr(task, "task_id", "")) or None
    )


def accept_suppression(
    buyer_id: str,
    *,
    scope: Optional[str] = None,
    target_variant_id: Optional[str] = None,
    source_group: Optional[str] = None,
    budget_cash: Any = None,
    ttl_seconds: Optional[Any] = None,
    expires_at: Optional[Any] = None,
    quote_id: Optional[str] = None,
    request_key: Optional[str] = None,
    correlation_id: Optional[str] = None,
    now: Any = None,
) -> Dict[str, Any]:
    """Reserve buyer cash into suppression escrow and activate the budget."""
    _ensure_ready()
    now_dt = _resolve_now(now)
    now_iso = _iso(now_dt)
    buyer = _actor(buyer_id)
    request_key = str(request_key).strip() if request_key is not None and str(request_key).strip() else None
    payload_hash = _canonical_hash(
        {
            "kind": "SUPPRESSION",
            "buyer_id": buyer,
            "scope": str(scope or "").strip().upper(),
            "target_variant_id": str(target_variant_id or "").strip() or None,
            "source_group": str(source_group or "").strip() or None,
            "budget_cash": str(budget_cash) if budget_cash is not None else None,
            "ttl_seconds": str(ttl_seconds) if ttl_seconds is not None else None,
            "expires_at": str(expires_at) if expires_at is not None else None,
            "quote_id": str(quote_id) if quote_id else None,
        }
    )
    with transaction():
        if request_key:
            replay = econ_db.get_request_row(request_key)
            if replay is not None:
                if replay.get("kind") != "SUPPRESSION" or replay.get("actor_id") != buyer or replay.get("payload_hash") != payload_hash:
                    raise NewsEconomyError(
                        "idempotency key was already used with a different request",
                        status_code=409,
                        code="IDEMPOTENCY_CONFLICT",
                    )
                result = json.loads(replay["result_json"])
                result["replayed"] = True
                return result

        scope_i, target, group = _resolve_scope(
            buyer, scope=scope, target_variant_id=target_variant_id, source_group=source_group
        )
        budget = _budget_cents(budget_cash)
        expiry, _expiry_mode, _ttl = _expiry(now_dt, ttl_seconds=ttl_seconds, expires_at=expires_at)
        price = promotion_price_cents()
        pricing = economy_pricing_snapshot()
        suppression_id = f"nes_{uuid4().hex}"
        reserved = budget

        if quote_id:
            quote = econ_db.get_quote_row(str(quote_id))
            quote_payload = _canonical_hash(
                {
                    "kind": "SUPPRESSION",
                    "buyer_id": buyer,
                    "scope": scope_i,
                    "target_variant_id": target,
                    "source_group": group,
                    "budget_cents": budget,
                    "expiry_mode": _expiry_mode,
                    "ttl_seconds": _ttl if _expiry_mode == "ttl" else None,
                    "expires_at": _iso(expiry) if _expiry_mode == "absolute" else None,
                }
            )
            if quote is None or quote.get("kind") != "SUPPRESSION" or quote.get("actor_id") != buyer:
                raise NewsEconomyError("quote not found", status_code=404, code="QUOTE_NOT_FOUND")
            if quote.get("used_at"):
                raise NewsEconomyError("quote already used", status_code=409, code="QUOTE_USED")
            q_exp = quote.get("expires_at")
            if q_exp and now_dt > parse_time_utc(q_exp):
                raise NewsEconomyError("quote expired; re-quote required", status_code=409, code="QUOTE_EXPIRED")
            if quote.get("payload_hash") != quote_payload:
                raise NewsEconomyError("quote does not match request", status_code=409, code="QUOTE_MISMATCH")
            if quote.get("pricing_json") != json.dumps(pricing, ensure_ascii=False, sort_keys=True, separators=(",", ":")):
                raise NewsEconomyError(
                    "pricing configuration changed; re-quote required", status_code=409, code="QUOTE_STALE"
                )
            econ_db.mark_quote_used(str(quote_id), now_iso)

        try:
            econ_db.move_cash_cents(
                from_account=buyer,
                to_account=SYSTEM_SUPPRESSION_ESCROW,
                amount_cents=reserved,
                event_id=f"{LEDGER_EVENT_PREFIX}reserve-suppression:{suppression_id}",
            )
        except ValueError as exc:
            raise NewsEconomyError("insufficient cash", code="INSUFFICIENT_CASH") from exc

        row = {
            "suppression_id": suppression_id,
            "quote_id": str(quote_id) if quote_id else None,
            "buyer_id": buyer,
            "scope": scope_i,
            "target_variant_id": target,
            "source_group": group,
            "unit_price_cents": price,
            "reserved_cents": reserved,
            "spent_cents": 0,
            "refunded_cents": 0,
            "status": "ACTIVE",
            "expires_at": _iso(expiry),
            "accepted_at": now_iso,
            "released_at": None,
            "request_key": request_key,
            "correlation_id": str(correlation_id) if correlation_id else None,
            "pricing_json": json.dumps(pricing, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        econ_db.insert_suppression_row(row)
        _enqueue_release_task(
            suppression_id=suppression_id,
            buyer=buyer,
            due_at=_iso(expiry),
            now_iso=now_iso,
        )
        result = _load_suppression_public(suppression_id) or {}
        result.update(
            {
                "quote_id": row["quote_id"],
                "quote_expires_at": None,
                "max_blocks_estimate": reserved // price if price else 0,
                "replayed": False,
            }
        )
        if request_key:
            econ_db.insert_request_row(
                request_key=request_key,
                kind="SUPPRESSION",
                actor_id=buyer,
                payload_hash=payload_hash,
                result=result,
                created_at=now_iso,
            )
        return result


def _release_one_in_tx(row: Mapping[str, Any], now_iso: str) -> Dict[str, Any]:
    suppression_id = str(row["suppression_id"])
    reserved = int(row.get("reserved_cents") or 0)
    spent = int(row.get("spent_cents") or 0)
    remaining = max(0, reserved - spent)
    if remaining > 0:
        econ_db.move_cash_cents(
            from_account=SYSTEM_SUPPRESSION_ESCROW,
            to_account=str(row["buyer_id"]),
            amount_cents=remaining,
            event_id=f"{LEDGER_EVENT_PREFIX}release-suppression:{suppression_id}",
        )
    econ_db.update_suppression_row(
        suppression_id,
        status="RELEASED",
        refunded_cents=remaining,
        released_at=now_iso,
        updated_at=now_iso,
    )
    return {"suppression_id": suppression_id, "refunded_cents": remaining, "refunded_cash": _cents_cash(remaining)}


def _release_due_in_tx(now_dt: datetime) -> List[Dict[str, Any]]:
    """Release all ACTIVE suppression budgets expired at ``now_dt`` (in caller tx)."""
    now_iso = _iso(now_dt)
    due = econ_db.list_due_suppression_rows(now_iso)
    released: List[Dict[str, Any]] = []
    for row in due:
        released.append(_release_one_in_tx(row, now_iso))
    return released


def release_expired(now: Any = None) -> Dict[str, Any]:
    """Refund unused suppression escrow whose window has ended (idempotent)."""
    _ensure_ready()
    now_dt = _resolve_now(now)
    with transaction():
        released = _release_due_in_tx(now_dt)
    return {
        "released_count": len(released),
        "items": released,
        "total_refunded_cents": sum(int(i["refunded_cents"]) for i in released),
        "released_at": _iso(now_dt),
    }


def handle_economy_release_task(task: Mapping[str, Any], now: Any = None) -> Dict[str, Any]:
    """Time-queue handler for ``NEWS_ECONOMY_RELEASE`` (sync, idempotent)."""
    payload = task.get("payload") if isinstance(task, Mapping) else None
    if not isinstance(payload, Mapping):
        payload = {}
    kind = str(payload.get("kind") or "").strip().lower()
    ident = str(payload.get("id") or "").strip()
    release_at = payload.get("release_at")
    now_dt = _resolve_now(now)
    now_iso = _iso(now_dt)
    _ensure_ready()
    with transaction():
        if kind != "suppression":
            return {
                "kind": kind or "unknown",
                "id": ident,
                "status": "NOT_APPLICABLE",
                "refunded_cents": 0,
                "events": [],
            }
        row = econ_db.get_suppression_row(ident)
        if row is None:
            return {
                "kind": "suppression",
                "id": ident,
                "status": "NOT_FOUND",
                "refunded_cents": 0,
                "events": [],
            }
        if row.get("status") == "RELEASED":
            return {
                "kind": "suppression",
                "id": ident,
                "status": "ALREADY_RELEASED",
                "refunded_cents": 0,
                "events": [],
            }
        due = parse_time_utc(release_at) if release_at else parse_time_utc(row["expires_at"])
        if now_dt < due:
            return {
                "kind": "suppression",
                "id": ident,
                # time-core contract: return DEFERRED + due_at for future work so
                # an early/direct invocation is re-queued rather than marked DONE.
                "status": "DEFERRED",
                "outcome": "NOT_DUE",
                "due_at": _iso(due),
                "reason": "NOT_DUE",
                "refunded_cents": 0,
                "events": [],
            }
        released = _release_one_in_tx(row, now_iso)
        return {
            "kind": "suppression",
            "id": ident,
            "status": "RELEASED",
            "refunded_cents": released["refunded_cents"],
            "events": [],
        }


def get_suppression(
    suppression_id: str,
    *,
    actor_id: Optional[str] = None,
    now: Any = None,
) -> Dict[str, Any]:
    """Owner-scoped public audit view; never returns blocked counterparties."""
    _ensure_ready()
    now_dt = _resolve_now(now)
    if actor_id is not None:
        actor = _actor(actor_id)
        # Lazy maintenance: expired budgets are released before the owner reads.
        with transaction():
            row = econ_db.get_suppression_row(str(suppression_id))
            if row is None or str(row.get("buyer_id") or "") != actor:
                raise NewsEconomyError("suppression not found", status_code=404, code="SUPPRESSION_NOT_FOUND")
            if row.get("status") == "ACTIVE" and raw_le(row.get("expires_at"), now_dt):
                _release_one_in_tx(row, _iso(now_dt))
        public = _load_suppression_public(str(suppression_id))
        if public is None:
            raise NewsEconomyError("suppression not found", status_code=404, code="SUPPRESSION_NOT_FOUND")
        return public
    public = _load_suppression_public(str(suppression_id))
    if public is None:
        raise NewsEconomyError("suppression not found", status_code=404, code="SUPPRESSION_NOT_FOUND")
    return public


def raw_le(expires_at: Any, now_dt: datetime) -> bool:
    try:
        return parse_time_utc(expires_at) <= now_dt
    except Exception:
        return True


def _promo_match(
    *,
    variant_id: str,
    source_group: str,
    channel: str,
    price_cents: int,
    cutoff_dt: datetime,
    now_dt: datetime,
) -> Tuple[Optional[Dict[str, Any]], str, int]:
    """Pick one active suppression budget and its cost for this opportunity."""
    candidates = [
        row
        for row in econ_db.list_suppression_rows(active_only=True)
        if parse_time_utc(row["accepted_at"]) <= cutoff_dt
        and parse_time_utc(row["expires_at"]) > now_dt
    ]
    candidates.sort(key=lambda r: (str(r.get("accepted_at") or ""), str(r.get("suppression_id") or "")))
    exact = [
        r
        for r in candidates
        if str(r.get("scope")) == "VERSION" and str(r.get("target_variant_id") or "") == variant_id
    ]
    source = [
        r
        for r in candidates
        if str(r.get("scope")) == "SOURCE" and str(r.get("source_group") or "") == source_group
    ]
    for bucket, scope_name in ((exact, "VERSION"), (source, "SOURCE")):
        for row in bucket:
            cost = price_cents if channel == "PROMOTION" else int(row["unit_price_cents"])
            remaining = int(row["reserved_cents"]) - int(row["spent_cents"])
            if cost > 0 and remaining >= cost:
                return row, scope_name, cost
    return None, "", 0


def _decision_public(row: Mapping[str, Any], *, replay: bool = False) -> Dict[str, Any]:
    return {
        "allowed": bool(int(row.get("allowed") or 0)),
        "suppressed": bool(int(row.get("suppressed") or 0)),
        "channel_blocked": bool(int(row.get("channel_blocked") or 0)),
        "reason": str(row.get("reason") or ""),
        "opportunity_id": str(row.get("opportunity_id") or ""),
        "channel": str(row.get("channel") or ""),
        "variant_id": str(row.get("variant_id") or ""),
        "source_group": str(row.get("source_group") or ""),
        "promotion_id": row.get("promotion_id"),
        "batch_index": row.get("batch_index"),
        "dedupe_key": str(row.get("dedupe_key") or ""),
        "cutoff_at": row.get("cutoff_at"),
        "price_cents": int(row.get("price_cents") or 0),
        "cost_cents": int(row.get("suppression_cost_cents") or 0),
        "suppression_cost_cents": int(row.get("suppression_cost_cents") or 0),
        "channel_fee_cents": int(row.get("channel_fee_cents") or 0),
        "refund_cents": int(row.get("refund_cents") or 0),
        "suppression_id": row.get("suppression_id"),
        "budget_scope": row.get("suppression_scope"),
        "remaining_budget_cents": int(row.get("remaining_suppression_cents") or 0),
        "decided_at": row.get("decided_at"),
        "replay": bool(replay),
    }


def pre_send_check(
    *,
    channel: str,
    opportunity_id: str,
    variant_id: str,
    root_variant_id: Optional[str] = None,
    source_group: Optional[str] = None,
    actor_id: Optional[str] = None,
    to_user: Optional[str] = None,
    dedupe_key: Optional[str] = None,
    price_per_delivery: Optional[Any] = None,
    promotion_id: Optional[str] = None,
    batch_index: Optional[int] = None,
    cutoff_at: Optional[Any] = None,
    channel_fee_ratio: Optional[Any] = None,
    now: Any = None,
    request_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Atomically decide one unsent opportunity and consume budget at most once.

    Call inside the sender's transaction (our writes join that transaction via
    a nested savepoint) before writing the delivery; blocked means the caller
    must not deliver.  Callers pass a stable ``opportunity_id`` (edge_id for
    natural forwards, opportunity row id for promotion batches) and the batch
    cutoff time (promotion) so suppression accepted after that batch's cutoff
    only affects later batches.
    """
    channel_i = str(channel or "").strip().upper()
    if channel_i not in {"NATURAL", "PROMOTION"}:
        raise NewsEconomyError("unsupported suppression channel", code="INVALID_CHANNEL")
    opp = str(opportunity_id or "").strip()
    if not opp:
        raise NewsEconomyError("opportunity_id is required", code="INVALID_REQUEST")
    variant = str(variant_id or "").strip()
    dedupe = str(dedupe_key or "").strip() or f"{channel_i.lower()}:{opp}"
    now_dt = _resolve_now(now)
    now_iso = _iso(now_dt)
    cutoff_dt = parse_time_utc(cutoff_at, name="cutoff_at") if cutoff_at is not None else now_dt
    _ensure_ready()
    with transaction():
        existing = econ_db.get_decision_by_dedupe(dedupe)
        if existing is None:
            existing = econ_db.get_decision_by_opportunity(opp, channel_i)
        if existing is not None:
            if str(existing.get("opportunity_id")) != opp or str(existing.get("channel")) != channel_i:
                raise NewsEconomyError(
                    "opportunity was already decided under a different key",
                    status_code=409,
                    code="OPPORTUNITY_CONFLICT",
                )
            return _decision_public(existing, replay=True)

        variant_row = news_db.get_variant(variant) if variant else None
        group = str(source_group or "").strip()
        if not group and root_variant_id:
            root_row = news_db.get_variant(str(root_variant_id))
            group = str((root_row or {}).get("card_id") or "")
        if not group and variant_row:
            group = str(variant_row.get("card_id") or "")
        if not variant or not group:
            raise NewsEconomyError("variant not accessible", status_code=404, code="VARIANT_NOT_ACCESSIBLE")

        if channel_i == "NATURAL":
            price_cents = 0
            fee_ratio = Decimal(0)
        else:
            if price_per_delivery is None:
                price_cents = promotion_price_cents()
            else:
                price_cents = _cash_to_cents(price_per_delivery, mode="half_up")
            if price_cents <= 0:
                raise NewsEconomyError("invalid promotion price", status_code=500, code="ECONOMY_CONFIG_INVALID")
            fee_ratio = (
                Decimal(str(channel_fee_ratio)) if channel_fee_ratio is not None else blocked_promo_fee_ratio()
            )
            if not fee_ratio.is_finite() or fee_ratio < 0 or fee_ratio > 1:
                raise NewsEconomyError("invalid channel fee ratio", status_code=500, code="ECONOMY_CONFIG_INVALID")
        fee_cents = int((Decimal(int(price_cents)) * fee_ratio).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) if channel_i == "PROMOTION" else 0
        refund_cents = max(0, int(price_cents) - fee_cents) if channel_i == "PROMOTION" else 0

        # Expired budgets are never eligible and are refunded lazily here.
        _release_due_in_tx(now_dt)
        candidate, scope_name, suppression_cost = _promo_match(
            variant_id=variant,
            source_group=group,
            channel=channel_i,
            price_cents=price_cents,
            cutoff_dt=cutoff_dt,
            now_dt=now_dt,
        )
        decision_id = f"ned_{uuid4().hex}"
        if candidate is None:
            row = {
                "decision_id": decision_id,
                "dedupe_key": dedupe,
                "opportunity_id": opp,
                "channel": channel_i,
                "allowed": 1,
                "suppressed": 0,
                "channel_blocked": 0,
                "reason": "ALLOWED",
                "variant_id": variant,
                "source_group": group,
                "actor_id": str(actor_id) if actor_id else None,
                "to_user": str(to_user) if to_user else None,
                "promotion_id": str(promotion_id) if promotion_id else None,
                "batch_index": int(batch_index) if batch_index is not None else None,
                "cutoff_at": _iso(cutoff_dt),
                "price_cents": int(price_cents),
                "suppression_cost_cents": 0,
                "channel_fee_cents": 0,
                "refund_cents": 0,
                "suppression_id": None,
                "suppression_scope": None,
                "remaining_suppression_cents": 0,
                "decided_at": now_iso,
                "created_at": now_iso,
            }
            econ_db.insert_decision_row(row)
            return _decision_public(row)

        suppression_id = str(candidate["suppression_id"])
        remaining_before = int(candidate["reserved_cents"]) - int(candidate["spent_cents"])
        remaining_after = remaining_before - suppression_cost
        econ_db.move_cash_cents(
            from_account=SYSTEM_SUPPRESSION_ESCROW,
            to_account=SYSTEM_REVENUE,
            amount_cents=suppression_cost,
            event_id=f"{LEDGER_EVENT_PREFIX}suppression-block:{decision_id}",
        )
        econ_db.update_suppression_row(
            suppression_id,
            spent_cents=int(candidate["spent_cents"]) + suppression_cost,
            updated_at=now_iso,
        )
        row = {
            "decision_id": decision_id,
            "dedupe_key": dedupe,
            "opportunity_id": opp,
            "channel": channel_i,
            "allowed": 0,
            "suppressed": 1,
            "channel_blocked": 1 if channel_i == "PROMOTION" else 0,
            "reason": "SUPPRESSED_BY_BUDGET",
            "variant_id": variant,
            "source_group": group,
            "actor_id": str(actor_id) if actor_id else None,
            "to_user": str(to_user) if to_user else None,
            "promotion_id": str(promotion_id) if promotion_id else None,
            "batch_index": int(batch_index) if batch_index is not None else None,
            "cutoff_at": _iso(cutoff_dt),
            "price_cents": int(suppression_cost),
            "suppression_cost_cents": int(suppression_cost),
            "channel_fee_cents": int(fee_cents),
            "refund_cents": int(refund_cents),
            "suppression_id": suppression_id,
            "suppression_scope": scope_name,
            "remaining_suppression_cents": int(remaining_after),
            "decided_at": now_iso,
            "created_at": now_iso,
        }
        econ_db.insert_decision_row(row)
        return _decision_public(row)


def audit_suppression(suppression_id: str) -> Optional[Dict[str, Any]]:
    """Internal audit including blocked counterparties (never player HTTP)."""
    return econ_db.audit_suppression(suppression_id)


TIME_TASK_HANDLERS = {"NEWS_ECONOMY_RELEASE": handle_economy_release_task}


__all__ = [
    "FEE_RATIO_ENV",
    "PRICE_ENV",
    "PRICING_VERSION",
    "TIME_TASK_HANDLERS",
    "accept_suppression",
    "audit_suppression",
    "blocked_promo_fee_ratio",
    "economy_pricing_snapshot",
    "get_suppression",
    "handle_economy_release_task",
    "pre_send_check",
    "promotion_price_cents",
    "quote_suppression",
    "release_expired",
]
