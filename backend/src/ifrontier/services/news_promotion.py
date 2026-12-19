"""M3 cash promotion: flat-priced, batched version promotion with escrow.

Design basis: 设计 25 §5, 设计 27 §3.5.  A player buys a specified version's
delivery to explicit recipients or their existing follow relations.  The new
path is flat-priced (``IF_NEWS_PROMOTION_PRICE_PER_DELIVERY``, default 5 cash)
and has **no depth surcharge**; the old ``/news/propagate`` route and its
500/1.0 depth formula are intentionally untouched as the baseline.

Lifecycle: quote (no money moves) -> accept (reserve full budget into
``system:news_promo_escrow``, create 3 deterministic batches and opportunities,
enqueue ``NEWS_PROMOTION_BATCH`` tasks) -> due batch handler (pre-send
suppression check, real delivery + receipt per opportunity, settle per actual
send) -> refund unused escrow for blocked/failed opportunities.  A blocked
promotion opportunity pays only the disclosed channel fee ratio (default 0.25;
1.00 is the experiment arm); the suppressor pays its own budget separately.

All public views are owner-scoped and redact the auto-selected audience: only
counts/timings/costs are returned.  No all-user or portfolio list is used as a
free targeting source, and the price never depends on class/caste.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from uuid import uuid4

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_delivery as nd_db
from ifrontier.infra.sqlite import news_economy as econ_db
from ifrontier.infra.sqlite.db import get_connection, is_transaction_active, room_id_var, transaction
from ifrontier.infra.sqlite.event_store import SqliteEventStore
from ifrontier.infra.sqlite.news_economy import (
    LEDGER_EVENT_PREFIX,
    NewsEconomyError,
    SYSTEM_PROMO_ESCROW,
    SYSTEM_REVENUE,
)
from ifrontier.services import news_suppression as suppression
from ifrontier.services.news_promotion_settle import (
    handle_promotion_batch_task,
    send_due_batches,
)
from ifrontier.services.game_time import economic_now, parse_time_utc
from ifrontier.services.news import NewsService
from ifrontier.services.news_access import can_read_variant, is_trusted_system_actor
from ifrontier.services.news_delivery_spec import delivery_correlation_id
from ifrontier.services.news_delivery_runner import deliver_targeted_recipient

PRICE_ENV = suppression.PRICE_ENV
FIRST_DELAY_MIN_ENV = "IF_NEWS_PROMOTE_FIRST_DELAY_MIN"
FIRST_DELAY_MAX_ENV = "IF_NEWS_PROMOTE_FIRST_DELAY_MAX"
INTERVAL_MIN_ENV = "IF_NEWS_PROMOTE_BATCH_INTERVAL_MIN"
INTERVAL_MAX_ENV = "IF_NEWS_PROMOTE_BATCH_INTERVAL_MAX"
BATCHES_ENV = "IF_NEWS_PROMOTE_BATCHES"
MAX_RECIPIENTS_ENV = "IF_NEWS_PROMOTE_MAX_RECIPIENTS"
DEFAULT_FIRST_DELAY = (6, 10)
DEFAULT_INTERVAL = (12, 20)
DEFAULT_BATCHES = 3
DEFAULT_MAX_RECIPIENTS = 100
DEFAULT_DEFAULT_LIMIT = 50
QUOTE_TTL_ENV = "IF_NEWS_ECONOMY_QUOTE_TTL_SECONDS"
DEFAULT_QUOTE_TTL_SECONDS = 60.0
DEFAULT_PRICE_CENTS = 500
PROMOTION_REASON = "PAID_PROMOTION"
CHANNEL_PROMOTION = "promotion"
BATCH_PLAN_PREFIX = "econ-promo:"

_log = logging.getLogger(__name__)


def _config_error(message: str) -> NewsEconomyError:
    return NewsEconomyError(
        f"invalid economy configuration ({message})", status_code=500, code="ECONOMY_CONFIG_INVALID"
    )


def _env_delay(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return int(default)
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise _config_error(name) from exc
    if not (value >= 0) or value != value or value in (float("inf"), float("-inf")):
        raise _config_error(name)
    if abs(value - round(value)) > 1e-9:
        raise _config_error(name)
    return int(round(value))


def _delay_config() -> Dict[str, Any]:
    first_min = _env_delay(FIRST_DELAY_MIN_ENV, DEFAULT_FIRST_DELAY[0])
    first_max = _env_delay(FIRST_DELAY_MAX_ENV, DEFAULT_FIRST_DELAY[1])
    int_min = _env_delay(INTERVAL_MIN_ENV, DEFAULT_INTERVAL[0])
    int_max = _env_delay(INTERVAL_MAX_ENV, DEFAULT_INTERVAL[1])
    if first_min > first_max or int_min > int_max:
        raise _config_error("promotion delay range")
    if first_min <= 0 or int_min <= 0:
        raise _config_error("promotion delay must be positive")
    batches = _env_delay(BATCHES_ENV, DEFAULT_BATCHES)
    if batches < 1 or batches > 10:
        raise _config_error(BATCHES_ENV)
    max_recipients = _env_delay(MAX_RECIPIENTS_ENV, DEFAULT_MAX_RECIPIENTS)
    if max_recipients < 1 or max_recipients > 1000:
        raise _config_error(MAX_RECIPIENTS_ENV)
    return {
        "first_min": first_min,
        "first_max": first_max,
        "interval_min": int_min,
        "interval_max": int_max,
        "batches": batches,
        "max_recipients": max_recipients,
    }


def _quote_ttl_seconds() -> float:
    raw = os.getenv(QUOTE_TTL_ENV)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_QUOTE_TTL_SECONDS
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise _config_error(QUOTE_TTL_ENV) from exc
    if not (value > 0) or value != value or value in (float("inf"), float("-inf")) or value > 3600:
        raise _config_error(QUOTE_TTL_ENV)
    return value


def _resolve_now(now: Any = None) -> datetime:
    if now is None:
        return economic_now()
    return parse_time_utc(now, name="now")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _cents_cash(cents: int) -> float:
    return int(cents) / 100.0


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
    # A cold room may have been initialized without the delivery-plan schema
    # (or a driver may call promotion as the very first action): the first paid
    # batch writes news_delivery plans/steps/receipts, and that DDL must happen
    # outside the batch transaction.  Idempotent; cached per connection.
    nd_db.ensure_schema()


def _pricing_snapshot() -> Dict[str, Any]:
    snapshot = suppression.economy_pricing_snapshot()
    snapshot.update(
        {
            "promotion_mode": "flat",
            "no_depth_surcharge": True,
            "first_batch_delay_seconds": [
                _env_delay(FIRST_DELAY_MIN_ENV, DEFAULT_FIRST_DELAY[0]),
                _env_delay(FIRST_DELAY_MAX_ENV, DEFAULT_FIRST_DELAY[1]),
            ],
            "subsequent_batch_interval_seconds": [
                _env_delay(INTERVAL_MIN_ENV, DEFAULT_INTERVAL[0]),
                _env_delay(INTERVAL_MAX_ENV, DEFAULT_INTERVAL[1]),
            ],
            "batch_count": _env_delay(BATCHES_ENV, DEFAULT_BATCHES),
        }
    )
    return snapshot


def _variant_or_error(actor: str, variant_id: Any) -> Dict[str, Any]:
    raw = str(variant_id or "").strip()
    if not raw:
        raise NewsEconomyError("variant not accessible", status_code=404, code="VARIANT_NOT_ACCESSIBLE")
    try:
        variant = news_db.get_variant(raw)
    except Exception:
        variant = None
    if variant is None or not can_read_variant(actor, variant):
        raise NewsEconomyError("variant not accessible", status_code=404, code="VARIANT_NOT_ACCESSIBLE")
    if not str(variant.get("card_id") or "").strip():
        raise NewsEconomyError("variant not accessible", status_code=404, code="VARIANT_NOT_ACCESSIBLE")
    return variant


def _normalize_mode(audience: Any, recipient_ids: Any) -> Tuple[str, Optional[List[str]], Optional[int]]:
    mode_raw: Optional[str] = None
    limit: Optional[int] = None
    explicit: Any = recipient_ids
    if isinstance(audience, Mapping):
        mode_raw = audience.get("mode")
        if explicit is None:
            explicit = audience.get("recipient_ids")
        if audience.get("limit") is not None:
            limit = audience.get("limit")
    elif isinstance(audience, str) and audience.strip():
        mode_raw = audience
    elif audience is not None:
        raise NewsEconomyError("invalid audience", code="INVALID_AUDIENCE")
    if mode_raw is None or str(mode_raw).strip() == "":
        mode_raw = "explicit" if explicit is not None else ""
    mode = str(mode_raw).strip().lower()
    aliases = {
        "explicit": "explicit",
        "recipients": "explicit",
        "direct": "explicit",
        "followers": "followers",
        "following": "following",
        "relations": "relations",
        "relation": "relations",
        "circle": "relations",
        "observation_circle": "relations",
    }
    if mode not in aliases:
        raise NewsEconomyError("audience mode must be explicit/followers/following/relations", code="INVALID_AUDIENCE")
    mode = aliases[mode]
    ids: Optional[List[str]] = None
    if mode == "explicit":
        if explicit is None:
            raise NewsEconomyError("explicit audience requires recipient_ids", code="INVALID_AUDIENCE")
        if isinstance(explicit, str) or not isinstance(explicit, (list, tuple, set)):
            raise NewsEconomyError("invalid recipient_ids", code="INVALID_AUDIENCE")
        ids = [str(v).strip().lower() for v in explicit if str(v or "").strip()]
    elif explicit is not None:
        raise NewsEconomyError("recipient_ids only apply to explicit audience", code="INVALID_AUDIENCE")
    if limit is not None:
        try:
            limit_i = int(limit)
        except (TypeError, ValueError) as exc:
            raise NewsEconomyError("invalid audience limit", code="INVALID_AUDIENCE") from exc
        if limit_i <= 0:
            raise NewsEconomyError("audience limit must be positive", code="INVALID_AUDIENCE")
        limit = limit_i
    return mode, ids, limit


def _recipient_exists(account_id: str) -> bool:
    conn = get_connection()
    row = conn.execute("SELECT 1 FROM accounts WHERE account_id = ? LIMIT 1", (account_id,)).fetchone()
    if row is not None:
        return True
    row = conn.execute("SELECT 1 FROM news_users WHERE user_id = ? LIMIT 1", (account_id,)).fetchone()
    return row is not None


def _resolve_recipients(
    actor: str,
    *,
    mode: str,
    explicit_ids: Optional[List[str]],
    limit: Optional[int],
    cfg: Mapping[str, Any],
) -> List[str]:
    max_recipients = int(cfg["max_recipients"])
    if mode == "explicit":
        assert explicit_ids is not None
        cap = max_recipients if limit is None else min(max_recipients, int(limit))
        raw = explicit_ids
        if limit is None and len(raw) > max_recipients:
            raise NewsEconomyError("too many recipients", code="RECIPIENT_LIMIT_EXCEEDED")
        selected: List[str] = []
        seen: set[str] = set()
        for uid in raw:
            if not uid or uid == actor or uid in seen:
                continue
            if not _recipient_exists(uid):
                raise NewsEconomyError("one or more recipients are unavailable", code="RECIPIENT_UNAVAILABLE")
            seen.add(uid)
            selected.append(uid)
            if len(selected) >= cap:
                break
        if not selected:
            raise NewsEconomyError("no qualified recipients", code="NO_QUALIFIED_RECIPIENTS")
        return selected

    try:
        followers = [str(u).strip().lower() for u in news_db.list_followers(followee_id=actor, limit=max_recipients)]
    except Exception:
        followers = []
    try:
        following = [str(u).strip().lower() for u in news_db.list_following(follower_id=actor, limit=max_recipients)]
    except Exception:
        following = []
    if mode == "followers":
        candidates = followers
    elif mode == "following":
        candidates = following
    else:
        candidates = followers + following
    available = sorted(
        {
            uid
            for uid in candidates
            if uid and uid != actor and _recipient_exists(uid)
        }
    )
    cap = max_recipients if limit is None else min(max_recipients, int(limit))
    selected = available[: max(0, cap)]
    if not selected:
        raise NewsEconomyError("no qualified recipients", code="NO_QUALIFIED_RECIPIENTS")
    return selected


def _prepare_audience(
    actor: str,
    *,
    audience: Any,
    recipient_ids: Any,
    limit: Optional[int],
    cfg: Mapping[str, Any],
) -> Tuple[str, List[str], Optional[int]]:
    mode, ids, eff_limit = _normalize_mode(audience, recipient_ids)
    if eff_limit is not None and eff_limit > int(cfg["max_recipients"]):
        raise NewsEconomyError("too many recipients", code="RECIPIENT_LIMIT_EXCEEDED")
    if limit is not None:
        try:
            limit_i = int(limit)
        except (TypeError, ValueError) as exc:
            raise NewsEconomyError("invalid audience limit", code="INVALID_AUDIENCE") from exc
        if limit_i <= 0:
            raise NewsEconomyError("audience limit must be positive", code="INVALID_AUDIENCE")
        eff_limit = limit_i
    recipients = _resolve_recipients(
        actor, mode=mode, explicit_ids=ids, limit=eff_limit, cfg=cfg
    )
    return mode, recipients, eff_limit


def _audience_hash_part(mode: str, explicit_ids: Optional[List[str]], limit: Optional[int]) -> Dict[str, Any]:
    return {
        "audience_mode": mode,
        "explicit_recipient_ids": list(explicit_ids) if mode == "explicit" and explicit_ids is not None else None,
        "limit": limit,
    }


def _promotion_payload_hash(
    *,
    actor: str,
    variant_id: str,
    mode: str,
    explicit_ids: Optional[List[str]],
    limit: Optional[int],
    quote_id: Optional[str] = None,
    max_spend_cash: Any = None,
) -> str:
    payload = {
        "kind": "PROMOTION",
        "actor_id": actor,
        "variant_id": str(variant_id),
        **_audience_hash_part(mode, explicit_ids, limit),
        "quote_id": str(quote_id) if quote_id else None,
        "max_spend_cash": str(max_spend_cash) if max_spend_cash is not None else None,
    }
    return _canonical_hash(payload)


def _quote_payload_hash(
    *, actor: str, variant_id: str, mode: str, explicit_ids: Optional[List[str]], limit: Optional[int]
) -> str:
    return _canonical_hash(
        {
            "kind": "PROMOTION",
            "actor_id": actor,
            "variant_id": str(variant_id),
            **_audience_hash_part(mode, explicit_ids, limit),
        }
    )


def _partition(recipients: Sequence[str], batch_count: int) -> List[List[str]]:
    n = len(recipients)
    b = max(1, min(int(batch_count), n))
    base, rem = divmod(n, b)
    chunks: List[List[str]] = []
    pos = 0
    for i in range(b):
        size = base + (1 if i < rem else 0)
        chunks.append(list(recipients[pos : pos + size]))
        pos += size
    return chunks


def _sample_delay_seconds(
    *,
    seed: str,
    batch_index: int,
    cfg: Mapping[str, Any],
) -> int:
    room = str(room_id_var.get() or "default")
    digest = hashlib.sha256(f"{room}:{seed}:batch:{int(batch_index)}".encode("utf-8")).digest()
    frac = int.from_bytes(digest[:8], "big") / float(1 << 64)
    if int(batch_index) == 0:
        lo, hi = int(cfg["first_min"]), int(cfg["first_max"])
    else:
        lo, hi = int(cfg["interval_min"]), int(cfg["interval_max"])
    return int(lo + int(frac * (hi - lo + 1)))


def _batch_schedule(
    *, accepted_at: datetime, seed: str, count: int, cfg: Mapping[str, Any]
) -> List[Dict[str, Any]]:
    chunks = _partition([f"slot-{i}" for i in range(count)], int(cfg["batches"]))
    schedule: List[Dict[str, Any]] = []
    cursor = accepted_at
    for i, chunk in enumerate(chunks):
        delay = _sample_delay_seconds(seed=seed, batch_index=i, cfg=cfg)
        due = cursor + timedelta(seconds=int(delay))
        if i == 0:
            due = accepted_at + timedelta(seconds=int(delay))
        cursor = due
        schedule.append({"batch_index": i, "due_at": _iso(due), "recipient_count": len(chunk), "delay_seconds": int(delay)})
    return schedule


def _promotion_public(row: Mapping[str, Any]) -> Dict[str, Any]:
    batches = econ_db.list_batch_rows(str(row["promotion_id"]))
    reserved = int(row["reserved_cents"])
    spent = int(row["spent_cents"])
    channel_fee = int(row["channel_fee_cents"])
    refunded = int(row["refunded_cents"])
    released = int(row["released_cents"])
    return {
        "promotion_id": str(row["promotion_id"]),
        "kind": "PROMOTION",
        "actor_id": str(row["actor_id"]),
        "variant_id": str(row["variant_id"]),
        "source_group": str(row["source_group"]),
        "audience_mode": str(row["audience_mode"]),
        "recipient_count": int(row["recipient_count"]),
        "status": str(row["status"]),
        "price_per_delivery_cash": _cents_cash(int(row["price_per_delivery_cents"])),
        "price_per_delivery_cents": int(row["price_per_delivery_cents"]),
        "reserved_cash": _cents_cash(reserved),
        "reserved_cents": reserved,
        "spent_cash": _cents_cash(spent),
        "spent_cents": spent,
        "channel_fee_cash": _cents_cash(channel_fee),
        "channel_fee_cents": channel_fee,
        "refunded_cash": _cents_cash(refunded),
        "refunded_cents": refunded,
        "released_cash": _cents_cash(released),
        "released_cents": released,
        "outlay_cash": _cents_cash(spent + channel_fee),
        "outlay_cents": spent + channel_fee,
        "remaining_escrow_cents": reserved - spent - channel_fee - refunded - released,
        "batch_count": len(batches),
        "sent_count": sum(int(b["sent_count"]) for b in batches),
        "blocked_count": sum(int(b["blocked_count"]) for b in batches),
        "failed_count": sum(int(b["failed_count"]) for b in batches),
        "delivery_cost_cents": sum(int(b["delivery_cost_cents"]) for b in batches),
        "suppression_paid_cents": sum(int(b["suppression_paid_cents"]) for b in batches),
        "channel_fee_ratio": float(Decimal(str(row["channel_fee_ratio"]))),
        "depth_surcharge": False,
        "legacy_baseline_preserved": True,
        "accepted_at": str(row["accepted_at"]),
        "completed_at": row.get("completed_at"),
        "quote_id": row.get("quote_id"),
        "pricing": json.loads(row["pricing_json"]) if row.get("pricing_json") else {},
        "batches": [
            {
                "batch_index": int(b["batch_index"]),
                "due_at": str(b["due_at"]),
                "status": str(b["status"]),
                "recipient_count": int(b["recipient_count"]),
                "sent_count": int(b["sent_count"]),
                "blocked_count": int(b["blocked_count"]),
                "failed_count": int(b["failed_count"]),
                "delivery_cost_cents": int(b["delivery_cost_cents"]),
                "channel_fee_cents": int(b["channel_fee_cents"]),
                "refunded_cents": int(b["refunded_cents"]),
                "suppression_paid_cents": int(b["suppression_paid_cents"]),
                "delivery_cost_cash": _cents_cash(int(b["delivery_cost_cents"])),
                "channel_fee_cash": _cents_cash(int(b["channel_fee_cents"])),
                "refunded_cash": _cents_cash(int(b["refunded_cents"])),
                "started_at": b.get("started_at"),
                "completed_at": b.get("completed_at"),
            }
            for b in batches
        ],
    }


def _load_promotion_public(promotion_id: str) -> Optional[Dict[str, Any]]:
    row = econ_db.get_promotion_row(promotion_id)
    if row is None:
        return None
    return _promotion_public(row)


def _quote_batches_estimate(
    *, quote_id: str, count: int, now_dt: datetime, cfg: Mapping[str, Any]
) -> List[Dict[str, Any]]:
    return _batch_schedule(accepted_at=now_dt, seed=quote_id, count=count, cfg=cfg)


def quote_promotion(
    variant_id: str,
    from_actor_id: str,
    *,
    audience: Any = None,
    recipient_ids: Any = None,
    limit: Optional[int] = None,
    request_key: Optional[str] = None,
    now: Any = None,
) -> Dict[str, Any]:
    """Non-reserving quote: flat price, recipient count, batch schedule."""
    _ensure_ready()
    now_dt = _resolve_now(now)
    actor = _actor(from_actor_id)
    variant = _variant_or_error(actor, variant_id)
    cfg = _delay_config()
    mode, recipients, eff_limit = _prepare_audience(
        actor, audience=audience, recipient_ids=recipient_ids, limit=limit, cfg=cfg
    )
    price = suppression.promotion_price_cents()
    pricing = _pricing_snapshot()
    quote_id = f"neq_{uuid4().hex}"
    created = _iso(now_dt)
    reserved = price * len(recipients)
    schedule = _quote_batches_estimate(quote_id=quote_id, count=len(recipients), now_dt=now_dt, cfg=cfg)
    quote_expires = now_dt + timedelta(seconds=_quote_ttl_seconds())
    result: Dict[str, Any] = {
        "quote_id": quote_id,
        "kind": "PROMOTION",
        "actor_id": actor,
        "variant_id": str(variant_id),
        "source_group": str(variant["card_id"]),
        "audience_mode": mode,
        "recipient_count": len(recipients),
        "batch_count": len(schedule),
        "price_per_delivery_cash": _cents_cash(price),
        "price_per_delivery_cents": price,
        "reserved_cash": _cents_cash(reserved),
        "reserved_cents": reserved,
        "batches": schedule,
        "first_delay_range": [int(cfg["first_min"]), int(cfg["first_max"])],
        "batch_interval_range": [int(cfg["interval_min"]), int(cfg["interval_max"])],
        "status": "QUOTED",
        "pricing": pricing,
        "depth_surcharge": False,
        "legacy_baseline_preserved": True,
        "created_at": created,
        "quote_expires_at": _iso(quote_expires),
    }
    econ_db.insert_quote(
        quote_id=quote_id,
        kind="PROMOTION",
        actor_id=actor,
        payload_hash=_quote_payload_hash(
            actor=actor,
            variant_id=str(variant_id),
            mode=mode,
            explicit_ids=_explicit_ids_for_hash(recipient_ids, audience) if mode == "explicit" else None,
            limit=eff_limit,
        ),
        request_key=request_key,
        result=result,
        pricing=pricing,
        created_at=created,
        expires_at=_iso(quote_expires),
    )
    if not is_transaction_active():
        get_connection().commit()
    return result


def _explicit_ids_for_hash(recipient_ids: Any, audience: Any) -> Optional[List[str]]:
    raw = recipient_ids
    if raw is None and isinstance(audience, Mapping):
        raw = audience.get("recipient_ids")
    if raw is None:
        return None
    if isinstance(raw, str) or not isinstance(raw, (list, tuple, set)):
        return None
    return [str(v).strip().lower() for v in raw if str(v or "").strip()]


def _parse_max_spend(max_spend_cash: Any) -> Optional[int]:
    if max_spend_cash is None or str(max_spend_cash).strip() == "":
        return None
    try:
        cash = Decimal(str(max_spend_cash))
    except (InvalidOperation, ValueError) as exc:
        raise NewsEconomyError("invalid budget", code="INVALID_BUDGET") from exc
    if not cash.is_finite() or cash < 0:
        raise NewsEconomyError("invalid budget", code="INVALID_BUDGET")
    return int((cash * Decimal(100)).to_integral_value(rounding=ROUND_HALF_UP))


def _enqueue_time_task(
    *,
    kind: str,
    dedupe_key: str,
    payload: Mapping[str, Any],
    due_at: str,
    actor_id: str,
    variant_id: Optional[str],
    card_id: Optional[str],
    source_group: Optional[str],
    correlation_id: Optional[str],
    seed: str,
    batch_index: Optional[int],
    now_iso: str,
) -> Optional[str]:
    """Best-effort enqueue via time-core (news_time); returns task_id if any."""
    enqueue = None
    ensure = None
    ensure_fallback = None
    for module_name in ("ifrontier.services.news_time", "ifrontier.infra.sqlite.news_time"):
        try:
            module = __import__(module_name, fromlist=["enqueue_task"])
        except Exception:
            continue
        enqueue = getattr(module, "enqueue_task", None)
        if enqueue is not None:
            ensure = getattr(module, "ensure_schema", None) or getattr(module, "ensure_news_time_schema", None)
            break
    if enqueue is None:
        return None
    if ensure is None:
        try:
            from ifrontier.infra.sqlite import news_time as time_db

            ensure_fallback = getattr(time_db, "ensure_schema", None)
        except Exception:
            ensure_fallback = None
    ensure = ensure or ensure_fallback
    if ensure is not None:
        try:
            ensure()
        except Exception:
            pass
    kwargs: Dict[str, Any] = {
        "kind": kind,
        "dedupe_key": dedupe_key,
        "payload": dict(payload),
        "due_at": due_at,
        "actor_id": actor_id,
        "variant_id": variant_id,
        "card_id": card_id,
        "source_group": source_group,
        "correlation_id": correlation_id,
        "seed": seed,
        "now": now_iso,
    }
    if batch_index is not None:
        kwargs["batch_index"] = int(batch_index)
    task, _created = enqueue(**kwargs)
    if isinstance(task, Mapping):
        return str(task.get("task_id") or "") or None
    return str(getattr(task, "task_id", "") or "") or None


def accept_promotion(
    variant_id: str,
    from_actor_id: str,
    *,
    audience: Any = None,
    recipient_ids: Any = None,
    limit: Optional[int] = None,
    quote_id: Optional[str] = None,
    max_spend_cash: Any = None,
    request_key: Optional[str] = None,
    correlation_id: Any = None,
    now: Any = None,
) -> Dict[str, Any]:
    """Reserve cash, create deterministic batches/opportunities, enqueue tasks."""
    _ensure_ready()
    now_dt = _resolve_now(now)
    now_iso = _iso(now_dt)
    actor = _actor(from_actor_id)
    request_key = str(request_key).strip() if request_key is not None and str(request_key).strip() else None
    quote_id_s = str(quote_id).strip() if quote_id is not None and str(quote_id).strip() else None
    payload_hash = _promotion_payload_hash(
        actor=actor,
        variant_id=str(variant_id),
        mode="",  # replaced below after normalisation; stored hash from normalized args
        explicit_ids=None,
        limit=None,
        quote_id=quote_id_s,
        max_spend_cash=max_spend_cash,
    )
    # Normalize audience before hashing so equivalent calls share an idempotency payload.
    mode_norm, ids_norm, limit_norm = _normalize_mode(audience, recipient_ids)
    if limit is not None:
        try:
            limit_i = int(limit)
        except (TypeError, ValueError) as exc:
            raise NewsEconomyError("invalid audience limit", code="INVALID_AUDIENCE") from exc
        if limit_i <= 0:
            raise NewsEconomyError("audience limit must be positive", code="INVALID_AUDIENCE")
        limit_norm = limit_i
    payload_hash = _promotion_payload_hash(
        actor=actor,
        variant_id=str(variant_id),
        mode=mode_norm,
        explicit_ids=ids_norm,
        limit=limit_norm,
        quote_id=quote_id_s,
        max_spend_cash=max_spend_cash,
    )
    with transaction():
        if request_key:
            replay = econ_db.get_request_row(request_key)
            if replay is not None:
                if (
                    replay.get("kind") != "PROMOTION"
                    or replay.get("actor_id") != actor
                    or replay.get("payload_hash") != payload_hash
                ):
                    raise NewsEconomyError(
                        "idempotency key was already used with a different request",
                        status_code=409,
                        code="IDEMPOTENCY_CONFLICT",
                    )
                result = json.loads(replay["result_json"])
                result["replayed"] = True
                return result

        variant = _variant_or_error(actor, variant_id)
        cfg = _delay_config()
        mode, recipients, eff_limit = _prepare_audience(
            actor, audience=audience, recipient_ids=recipient_ids, limit=limit, cfg=cfg
        )
        price = suppression.promotion_price_cents()
        pricing = _pricing_snapshot()
        fee_ratio = suppression.blocked_promo_fee_ratio()
        reserved = price * len(recipients)
        max_spend_cents = _parse_max_spend(max_spend_cash)
        if max_spend_cents is not None and reserved > max_spend_cents:
            raise NewsEconomyError(
                "budget below required reservation; raise max_spend_cash or target fewer recipients",
                code="BUDGET_EXCEEDED",
            )
        promotion_id = f"nep_{uuid4().hex}"
        seed = quote_id_s or promotion_id
        if quote_id_s:
            quote = econ_db.get_quote_row(quote_id_s)
            if quote is None or quote.get("kind") != "PROMOTION" or quote.get("actor_id") != actor:
                raise NewsEconomyError("quote not found", status_code=404, code="QUOTE_NOT_FOUND")
            if quote.get("used_at"):
                raise NewsEconomyError("quote already used", status_code=409, code="QUOTE_USED")
            if quote.get("expires_at") and now_dt > parse_time_utc(quote["expires_at"]):
                raise NewsEconomyError("quote expired; re-quote required", status_code=409, code="QUOTE_EXPIRED")
            quote_hash = _quote_payload_hash(
                actor=actor,
                variant_id=str(variant_id),
                mode=mode,
                explicit_ids=ids_norm if mode == "explicit" else None,
                limit=eff_limit,
            )
            if quote.get("payload_hash") != quote_hash:
                raise NewsEconomyError("quote does not match request", status_code=409, code="QUOTE_MISMATCH")
            if quote.get("pricing_json") != json.dumps(pricing, ensure_ascii=False, sort_keys=True, separators=(",", ":")):
                raise NewsEconomyError(
                    "pricing configuration changed; re-quote required", status_code=409, code="QUOTE_STALE"
                )
            quoted = json.loads(quote.get("result_json") or "{}")
            if int(quoted.get("recipient_count") or 0) != len(recipients):
                raise NewsEconomyError(
                    "audience changed since quote; re-quote required", status_code=409, code="QUOTE_STALE"
                )
            econ_db.mark_quote_used(quote_id_s, now_iso)

        try:
            econ_db.move_cash_cents(
                from_account=actor,
                to_account=SYSTEM_PROMO_ESCROW,
                amount_cents=reserved,
                event_id=f"{LEDGER_EVENT_PREFIX}reserve-promo:{promotion_id}",
            )
        except ValueError as exc:
            raise NewsEconomyError("insufficient cash", code="INSUFFICIENT_CASH") from exc

        chunks = _partition(recipients, int(cfg["batches"]))
        schedule = _batch_schedule(
            accepted_at=now_dt, seed=seed, count=len(recipients), cfg=cfg
        )
        # Ensure the deterministic schedule's chunking matches the real chunks.
        assert len(chunks) == len(schedule)
        pricing_json = json.dumps(pricing, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        econ_db.insert_promotion_row(
            {
                "promotion_id": promotion_id,
                "quote_id": quote_id_s,
                "actor_id": actor,
                "variant_id": str(variant_id),
                "card_id": str(variant["card_id"]),
                "source_group": str(variant["card_id"]),
                "audience_mode": mode,
                "recipient_count": len(recipients),
                "price_per_delivery_cents": price,
                "reserved_cents": reserved,
                "spent_cents": 0,
                "channel_fee_cents": 0,
                "refunded_cents": 0,
                "released_cents": 0,
                "channel_fee_ratio": str(fee_ratio),
                "status": "ACTIVE",
                "pricing_json": pricing_json,
                "request_key": request_key,
                "correlation_id": str(correlation_id) if correlation_id else None,
                "accepted_at": now_iso,
                "created_at": now_iso,
                "updated_at": now_iso,
                "completed_at": None,
            }
        )
        created_at = now_iso
        for batch_index, (chunk, sched) in enumerate(zip(chunks, schedule)):
            due_at = str(sched["due_at"])
            econ_db.insert_batch_row(
                {
                    "promotion_id": promotion_id,
                    "batch_index": batch_index,
                    "due_at": due_at,
                    "status": "PENDING",
                    "recipient_count": len(chunk),
                    "sent_count": 0,
                    "blocked_count": 0,
                    "failed_count": 0,
                    "delivery_cost_cents": 0,
                    "channel_fee_cents": 0,
                    "refunded_cents": 0,
                    "suppression_paid_cents": 0,
                    "created_at": created_at,
                    "started_at": None,
                    "completed_at": None,
                    "task_id": None,
                    "result_json": None,
                }
            )
            for recipient in chunk:
                opp_id = f"neo_{uuid4().hex}"
                econ_db.insert_opportunity_row(
                    {
                        "opportunity_id": opp_id,
                        "promotion_id": promotion_id,
                        "batch_index": batch_index,
                        "recipient_id": recipient,
                        "variant_id": str(variant_id),
                        "source_group": str(variant["card_id"]),
                        "batch_cutoff_at": due_at,
                        "dedupe_key": f"promotion:{opp_id}",
                        "status": "PENDING",
                        "price_cents": price,
                        "delivery_cost_cents": 0,
                        "channel_fee_cents": 0,
                        "refunded_cents": 0,
                        "suppression_id": None,
                        "suppression_scope": None,
                        "suppression_paid_cents": 0,
                        "delivery_id": None,
                        "receipt_id": None,
                        "reason": None,
                        "created_at": created_at,
                        "settled_at": None,
                    }
                )
        # Enqueue all batch tasks inside the same transaction; time-core's
        # enqueue is idempotent and joins this transaction.  If its module is
        # not present (service tests / early checkout), fallback send_due_batches
        # still works from the persisted rows.
        for sched in schedule:
            batch_i = int(sched["batch_index"])
            task_id = _enqueue_time_task(
                kind="NEWS_PROMOTION_BATCH",
                dedupe_key=f"news_promotion_batch:{promotion_id}:{batch_i}",
                payload={
                    "promotion_id": promotion_id,
                    "batch_index": batch_i,
                    "due_at": str(sched["due_at"]),
                },
                due_at=str(sched["due_at"]),
                actor_id=actor,
                variant_id=str(variant_id),
                card_id=str(variant["card_id"]),
                source_group=str(variant["card_id"]),
                correlation_id=promotion_id,
                seed=seed,
                batch_index=batch_i,
                now_iso=now_iso,
            )
            if task_id:
                econ_db.update_batch_row(promotion_id, batch_i, task_id=task_id)
        result = _load_promotion_public(promotion_id) or {}
        result.update(
            {
                "quote_id": quote_id_s,
                "quote_expires_at": None,
                "replayed": False,
            }
        )
        if request_key:
            econ_db.insert_request_row(
                request_key=request_key,
                kind="PROMOTION",
                actor_id=actor,
                payload_hash=payload_hash,
                result=result,
                created_at=now_iso,
            )
        return result


def get_promotion(promotion_id: str, *, actor_id: Optional[str] = None, now: Any = None) -> Dict[str, Any]:
    """Owner-scoped public view; redacts auto audience and counterparties."""
    _ensure_ready()
    promotion_id_s = str(promotion_id or "").strip()
    if actor_id is not None:
        actor = _actor(actor_id)
        row = econ_db.get_promotion_row(promotion_id_s)
        if row is None or str(row.get("actor_id") or "") != actor:
            raise NewsEconomyError("promotion not found", status_code=404, code="PROMOTION_NOT_FOUND")
    else:
        row = econ_db.get_promotion_row(promotion_id_s)
        if row is None:
            raise NewsEconomyError("promotion not found", status_code=404, code="PROMOTION_NOT_FOUND")
    return _promotion_public(row)


def audit_promotion(promotion_id: str) -> Optional[Dict[str, Any]]:
    """Internal audit including recipient/suppression rows; never player HTTP."""
    return econ_db.audit_promotion(promotion_id)


TIME_TASK_HANDLERS = {"NEWS_PROMOTION_BATCH": handle_promotion_batch_task}


__all__ = [
    "BATCHES_ENV",
    "FIRST_DELAY_MAX_ENV",
    "FIRST_DELAY_MIN_ENV",
    "INTERVAL_MAX_ENV",
    "INTERVAL_MIN_ENV",
    "MAX_RECIPIENTS_ENV",
    "PRICE_ENV",
    "TIME_TASK_HANDLERS",
    "accept_promotion",
    "audit_promotion",
    "get_promotion",
    "handle_promotion_batch_task",
    "quote_promotion",
    "send_due_batches",
]
