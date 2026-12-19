"""Shared M2-A propagation statistics/config/lineage/receipt helpers.

Extracted from the former monolithic ``news_propagation`` module (same public
behaviour).  This module owns:

* timing/flow environment configuration (delegating sampling/window to
  time-core ``news_time`` where canonical);
* room seed + deterministic seeded draws persisted by callers;
* immutable source-root lineage/window and material privacy/restriction checks;
* first-effective-receipt ledger helpers (shared by reaction/propagation
  consumers) and the dedupe-key helpers;
* small audit/observable helpers used by balance-lab and tests.

No task handlers or HTTP routes live here.  ``news_propagation`` re-exports the
public names for compatibility.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite import news_flow as flow_db
from ifrontier.infra.sqlite.db import get_connection, room_id_var
from ifrontier.services import news_time
from ifrontier.services.game_time import economic_now, parse_time_utc
from ifrontier.services.news_access import broadcast_rows_for
from ifrontier.services.news_evidence_primitives import (
    identity_variants,
    normalize_identity,
)

_LOG = logging.getLogger(__name__)


KIND_FORWARD = news_time.KIND_PROPAGATION_FORWARD


KIND_DELIVER = news_time.KIND_PROPAGATION_DELIVER


NATURAL_PROBABILITY_ENV = "IF_NEWS_NATURAL_FORWARD_PROBABILITY"


NATURAL_ALLOW_PRIVATE_ENV = "IF_NEWS_NATURAL_ALLOW_PRIVATE"


NATURAL_ALLOW_PROTECTED_MARKET_ENV = "IF_NEWS_NATURAL_ALLOW_PROTECTED_MARKET"


NATURAL_FORWARD_PLAYERS_ENV = "IF_NEWS_NATURAL_FORWARD_PLAYERS"


NATURAL_FALLBACK_ENV = "IF_NEWS_NATURAL_FALLBACK_TO_REACHABLE"


NATURAL_TARGETS_MIN_ENV = "IF_NEWS_NATURAL_TARGETS_MIN"


NATURAL_TARGETS_MAX_ENV = "IF_NEWS_NATURAL_TARGETS_MAX"


NATURAL_MAX_DEPTH_ENV = "IF_NEWS_NATURAL_MAX_DEPTH"


NATURAL_MAX_EDGES_ENV = "IF_NEWS_NATURAL_MAX_EDGES_PER_VARIANT"


NATURAL_RESTRICTED_REASONS_ENV = "IF_NEWS_NATURAL_RESTRICTED_REASONS"


FLOW_SEED_ENV = "IF_NEWS_FLOW_SEED"


FORWARD_MAX_TARGETS_ENV = "IF_NEWS_FORWARD_MAX_TARGETS"


FORWARD_FOLLOWERS_LIMIT_ENV = "IF_NEWS_FORWARD_FOLLOWERS_LIMIT"


DEFAULT_NATURAL_PROBABILITY = 0.6


DEFAULT_TARGETS_MIN = 1


DEFAULT_TARGETS_MAX = 3


DEFAULT_MAX_DEPTH = 32


DEFAULT_MAX_EDGES_PER_VARIANT = 200


DEFAULT_FORWARD_MAX_TARGETS = 20


DEFAULT_RESTRICTED_REASONS = (
    "PRIVATE_BRIEF",
    "PERSONAL_REVIEW",
    "EXTERNAL_RECEIPT",
    "NPC_QUOTE_RESULT",
    "RESTRICTED_EVIDENCE",
    "SECRET_ORIGINAL",
)


RESTRICTED_CARD_TAGS = frozenset(
    {"restricted_evidence", "secret_original", "private_material", "restricted", "private"}
)


_MANUAL_REASON = "MANUAL_FORWARD"


_NATURAL_REASON = "NATURAL_FORWARD"


_PROMOTION_REASON = "PROMOTION_FORWARD"


_REASON_BY_CHANNEL = {
    "MANUAL": _MANUAL_REASON,
    "NATURAL": _NATURAL_REASON,
    "PROMOTION": _PROMOTION_REASON,
}


class NewsFlowError(ValueError):
    """Expected propagation refusal with a safe message and HTTP status."""

    def __init__(self, detail: str, *, status_code: int = 400, code: str = "NEWS_FLOW_ERROR") -> None:
        super().__init__(detail)
        self.detail = str(detail)
        self.status_code = int(status_code)
        self.code = str(code)


def _env_raw(name: str) -> str:
    return str(os.getenv(name) or "").strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_raw(name).lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off"}


def _env_float(name: str, default: float, *, minimum: float | None = None, maximum: float | None = None) -> float:
    raw = _env_raw(name)
    value = float(default if not raw else raw)
    if minimum is not None and value < minimum:
        value = minimum
    if maximum is not None and value > maximum:
        value = maximum
    return value


def _env_int(name: str, default: int, *, minimum: int = 0, maximum: int = 1_000_000) -> int:
    raw = _env_raw(name)
    try:
        value = int(default if not raw else raw)
    except (TypeError, ValueError):
        value = int(default)
    return max(minimum, min(maximum, value))


def natural_window_seconds() -> int:
    """Source-root natural propagation window in room seconds (default 180)."""
    try:
        return int(news_time.natural_window_seconds())
    except Exception:  # pragma: no cover - news_time is always present in-tree
        return _env_int("IF_NEWS_NATURAL_WINDOW_SECONDS", 180, minimum=0)


def natural_forward_probability() -> float:
    return _env_float(NATURAL_PROBABILITY_ENV, DEFAULT_NATURAL_PROBABILITY, minimum=0.0, maximum=1.0)


def natural_targets_range() -> Tuple[int, int]:
    low = _env_int(NATURAL_TARGETS_MIN_ENV, DEFAULT_TARGETS_MIN, minimum=1, maximum=20)
    high = _env_int(NATURAL_TARGETS_MAX_ENV, DEFAULT_TARGETS_MAX, minimum=1, maximum=20)
    return low, max(low, high)


def max_natural_depth() -> int:
    return _env_int(NATURAL_MAX_DEPTH_ENV, DEFAULT_MAX_DEPTH, minimum=1, maximum=1000)


def max_natural_edges_per_variant() -> int:
    return _env_int(NATURAL_MAX_EDGES_ENV, DEFAULT_MAX_EDGES_PER_VARIANT, minimum=1, maximum=100000)


def forward_max_targets() -> int:
    return _env_int(FORWARD_MAX_TARGETS_ENV, DEFAULT_FORWARD_MAX_TARGETS, minimum=1, maximum=100)


def forward_followers_limit() -> int:
    return _env_int(FORWARD_FOLLOWERS_LIMIT_ENV, DEFAULT_FORWARD_MAX_TARGETS, minimum=1, maximum=100)


def _restricted_reasons() -> set[str]:
    raw = _env_raw(NATURAL_RESTRICTED_REASONS_ENV)
    if raw:
        return {part.strip().upper() for part in raw.split(",") if part.strip()}
    return set(DEFAULT_RESTRICTED_REASONS)


def _delay_bounds(kind: str) -> Tuple[int, int]:
    """(min, max) delay for a propagation task kind; time-core config is canonical."""
    try:
        cfg = news_time.load_timing_config()
        pair = cfg.natural_forward_delay if kind == KIND_FORWARD else cfg.transfer_delay
        return int(pair[0]), int(pair[1])
    except Exception:  # pragma: no cover
        names = (
            ("IF_NEWS_NATURAL_FORWARD_DELAY_MIN", "IF_NEWS_NATURAL_FORWARD_DELAY_MAX", 14, 32)
            if kind == KIND_FORWARD
            else ("IF_NEWS_TRANSFER_DELAY_MIN", "IF_NEWS_TRANSFER_DELAY_MAX", 3, 6)
        )
        lo = _env_int(names[0], names[2], minimum=0, maximum=3600)
        hi = _env_int(names[1], names[3], minimum=0, maximum=3600)
        return lo, max(lo, hi)


def _sample_delay(kind: str, seed: str) -> int:
    """Deterministic in-game delay seconds; identical to time-core sampling."""
    try:
        return int(news_time.sample_delay(kind, seed))
    except Exception:  # pragma: no cover
        lo, hi = _delay_bounds(kind)
        if hi <= lo:
            return int(lo)
        raw = hashlib.sha256(f"{kind}:{seed}".encode("utf-8")).digest()
        return int(lo + (int.from_bytes(raw[:8], "big") % (hi - lo + 1)))


def _now(now: Any = None) -> datetime:
    if now is None:
        return economic_now()
    return parse_time_utc(now, name="now")


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    try:
        return parse_time_utc(value, name="time")
    except Exception:
        return None


def _room_id() -> str:
    return str(room_id_var.get() or "default")


def _flow_seed() -> str:
    existing = flow_db.get_meta("flow_seed")
    if existing:
        return existing
    env = _env_raw(FLOW_SEED_ENV)
    value = env or hashlib.sha256(f"ifrontier:news-flow:{_room_id()}".encode("utf-8")).hexdigest()[:16]
    return flow_db.set_meta_if_absent("flow_seed", value)


def _unit(seed: str, *parts: Any) -> float:
    """Stable fraction in [0, 1) from ``seed`` and labelled parts."""
    text = "|".join([str(seed), *[str(p) for p in parts]])
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def _digest(seed: str, *parts: Any, length: int = 24) -> str:
    text = "|".join([str(seed), *[str(p) for p in parts]])
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def _ident_set(values: Iterable[Any]) -> set[str]:
    out: set[str] = set()
    for value in values:
        out.update(identity_variants(value))
    return out


def _same_identity(left: Any, right: Any) -> bool:
    return bool(identity_variants(left) & identity_variants(right))


def _walk_root(variant: Mapping[str, Any]) -> Dict[str, Any]:
    """Walk parent links to the root of the same-source version chain."""
    current: Mapping[str, Any] = variant
    seen: set[str] = set()
    for _ in range(128):
        variant_id = str(current.get("variant_id") or "")
        if variant_id:
            if variant_id in seen:
                break
            seen.add(variant_id)
        parent_id = str(current.get("parent_variant_id") or "").strip()
        if not parent_id:
            break
        parent = news_db.get_variant(parent_id)
        if parent is None:
            break
        current = parent
    return dict(current)


def _earliest_delivery_time(variant_id: str) -> Optional[datetime]:
    try:
        row = get_connection().execute(
            "SELECT delivered_at FROM news_deliveries WHERE variant_id = ? "
            "ORDER BY delivered_at ASC, rowid ASC LIMIT 1",
            (str(variant_id),),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return _parse_dt(row["delivered_at"]) if row is not None else None


def source_context(variant: Mapping[str, Any], *, now: Any = None) -> Dict[str, Any]:
    """Immutable source-root context for one version (window bound to root time)."""
    root = _walk_root(variant)
    root_variant_id = str(root.get("variant_id") or variant.get("variant_id") or "")
    root_card_id = str(root.get("card_id") or variant.get("card_id") or "")
    root_published = _parse_dt(root.get("published_at")) or _parse_dt(root.get("created_at"))
    if root_published is None:
        root_published = _earliest_delivery_time(root_variant_id)
    if root_published is None:
        fallback = _now(now)
        stored = flow_db.set_meta_if_absent(f"root_published_at:{root_variant_id}", _iso(fallback))
        root_published = _parse_dt(stored) or fallback
    window_end = root_published + timedelta(seconds=natural_window_seconds())
    return {
        "root_row": root,
        "root_variant_id": root_variant_id,
        "root_card_id": root_card_id,
        "source_group": root_card_id,
        "root_published_at": _iso(root_published),
        "natural_window_end": _iso(window_end),
        "_root_published_dt": root_published,
        "_window_end_dt": window_end,
    }


def _is_public_at(variant_id: str, at: Optional[datetime]) -> bool:
    rows = broadcast_rows_for(str(variant_id or ""))
    if not rows:
        return False
    if at is None:
        return True
    for row in rows:
        when = _parse_dt(row.get("broadcasted_at"))
        if when is None or when <= at:
            return True
    return False


def _card_tags(card: Any) -> set[str]:
    if card is None:
        return set()
    tags = getattr(card, "tags", None)
    if tags is None and isinstance(card, Mapping):
        tags = card.get("tags")
    try:
        return {str(tag or "").strip().lower() for tag in (tags or [])}
    except TypeError:
        return set()


def _inventory_instances(root_card_id: str, root_variant_id: str) -> List[Dict[str, Any]]:
    try:
        rows = get_connection().execute(
            "SELECT * FROM news_inventory_instances WHERE card_id = ? AND variant_id = ?",
            (str(root_card_id), str(root_variant_id)),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(row) for row in rows]


def _instance_disclose_right(instance: Mapping[str, Any]) -> bool:
    try:
        from ifrontier.services.news_market_common import effective_rights

        return bool(effective_rights(instance).get("disclose"))
    except Exception:
        return False


def _delivery_material_rows(variant_ids: Sequence[str]) -> List[Dict[str, Any]]:
    ids = [str(v) for v in variant_ids if str(v or "").strip()]
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    try:
        rows = get_connection().execute(
            f"SELECT visibility_level, delivery_reason, delivered_at FROM news_deliveries "
            f"WHERE variant_id IN ({marks}) ORDER BY delivered_at ASC, rowid ASC",
            tuple(ids),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(row) for row in rows]


def material_restriction(
    variant: Mapping[str, Any], *, as_of: Any = None
) -> Tuple[bool, str]:
    """Intrinsic privacy/restriction of a version's material (no env opt-ins).

    Public broadcast of the exact version (at/before ``as_of``) makes it public.
    Otherwise:
    * protected market/inventory originals (no effective ``disclose`` right)
      are restricted, including same-source descendants, unless the root was
      already publicly broadcast;
    * private/restricted evidence-style deliveries, PRIVATE visibility and
      restricted card tags are restricted for the exact version (and, while the
      root is not public, inherited from the source root's deliveries/tags).
    This predicate drives delivery visibility/metadata.  Natural auto-spread
    eligibility additionally applies the explicit opt-in flags in
    :func:`natural_material_block`.
    """
    variant_id = str(variant.get("variant_id") or "")
    ctx = source_context(variant, now=as_of)
    when = _now(as_of) if as_of is not None else _now(None)
    root_variant_id = ctx["root_variant_id"]
    root_card_id = ctx["root_card_id"]
    if _is_public_at(variant_id, when):
        return False, ""
    root_public = _is_public_at(root_variant_id, when)

    if not root_public:
        instances = _inventory_instances(root_card_id, root_variant_id)
        if instances and not any(_instance_disclose_right(inst) for inst in instances):
            return True, "PROTECTED_MARKET_ORIGINAL"

    card = news_db.get_main_card(root_card_id) if root_card_id else None
    if _card_tags(card) & RESTRICTED_CARD_TAGS:
        return True, "RESTRICTED_MATERIAL"
    scoped_ids = [variant_id] if root_public else [root_variant_id, variant_id]
    rows = _delivery_material_rows(scoped_ids)
    reasons = _restricted_reasons()
    for row in rows:
        reason = str(row.get("delivery_reason") or "").strip().upper()
        if reason in reasons:
            return True, "RESTRICTED_MATERIAL"
        if str(row.get("visibility_level") or "").strip().upper() == "PRIVATE":
            return True, "PRIVATE_MATERIAL"
    return False, ""


def natural_material_block(
    variant: Mapping[str, Any], *, as_of: Any = None
) -> Tuple[bool, str]:
    """Whether natural auto-spread is blocked, after explicit opt-in flags.

    ``IF_NEWS_NATURAL_ALLOW_PRIVATE`` lifts private/restricted-evidence block;
    ``IF_NEWS_NATURAL_ALLOW_PROTECTED_MARKET`` lifts the protected market
    original block.  Both default off.  Manual targeted forwarding is never
    blockable and always preserves the intrinsic visibility; these flags only
    let the server's natural-forward decision consider otherwise-restricted
    material (the resulting edge still carries private visibility when the
    material is intrinsically private).
    """
    restricted, reason = material_restriction(variant, as_of=as_of)
    if not restricted:
        return False, ""
    if reason == "PROTECTED_MARKET_ORIGINAL" and _env_bool(NATURAL_ALLOW_PROTECTED_MARKET_ENV, False):
        return False, ""
    if reason in {"PRIVATE_MATERIAL", "RESTRICTED_MATERIAL"} and _env_bool(NATURAL_ALLOW_PRIVATE_ENV, False):
        return False, ""
    return True, reason


def _delivery_row(delivery_id: str) -> Optional[Dict[str, Any]]:
    try:
        row = get_connection().execute(
            "SELECT rowid AS _rowid, * FROM news_deliveries WHERE delivery_id = ? LIMIT 1",
            (str(delivery_id),),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return dict(row) if row is not None else None


def _delivery_rows_for(user: str, variant_id: str) -> List[Dict[str, Any]]:
    try:
        rows = get_connection().execute(
            "SELECT rowid AS _rowid, * FROM news_deliveries "
            "WHERE to_player_id = ? AND variant_id = ? "
            "ORDER BY delivered_at ASC, rowid ASC",
            (str(user), str(variant_id)),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(row) for row in rows]


def _first_delivery_row_for(user: str, variant_id: str) -> Optional[Dict[str, Any]]:
    rows = _delivery_rows_for(user, variant_id)
    return rows[0] if rows else None


def _edges_for_delivery(delivery_id: str) -> List[Dict[str, Any]]:
    return flow_db.list_edges(delivery_id=str(delivery_id), limit=10)


def _receipt_from_deliveries(user: str, variant_id: str) -> Optional[Dict[str, Any]]:
    rows = _delivery_rows_for(user, variant_id)
    if not rows:
        return None
    first = rows[0]
    return {
        "user_id": normalize_identity(user),
        "variant_id": str(variant_id),
        "first_delivery_id": str(first.get("delivery_id") or ""),
        "first_delivered_at": str(first.get("delivered_at") or ""),
        "first_channel": str(first.get("delivery_reason") or ""),
        "mention_count": len(rows),
        "last_mentioned_at": str(rows[-1].get("delivered_at") or ""),
        "last_delivery_id": str(rows[-1].get("delivery_id") or ""),
        "source": "deliveries",
    }


def first_effective_receipt(user_id: str, variant_id: str) -> Optional[Dict[str, Any]]:
    """Shared read helper for reaction/propagation dedupe consumers.

    Returns the first room-clock receipt of the exact version by ``user_id`` and
    the number of mentions.  Reads the ledger when present, otherwise derives
    the same answer from ``news_deliveries`` (no writes).  ``is_first`` is not
    defined here; callers compare their delivery_id with ``first_delivery_id``.
    """
    user = normalize_identity(user_id)
    variant = str(variant_id or "")
    if not user or not variant:
        return None
    flow_db.ensure_schema()
    ledger = flow_db.get_receipt(user, variant)
    derived = _receipt_from_deliveries(user, variant)
    if ledger is None:
        if derived is None:
            return None
        return {**derived, "source": "deliveries", "natural_opportunity_id": None, "natural_opportunity_status": None}
    if derived is not None:
        # Earliest row is authoritative if old/duplicate rows predate the ledger.
        if str(derived["first_delivered_at"]) < str(ledger.get("first_delivered_at") or "9999"):
            merged = {**ledger, **derived}
            merged["source"] = "deliveries+ledger"
        else:
            merged = {**ledger, "source": "ledger"}
            merged["mention_count"] = max(int(ledger.get("mention_count") or 0), int(derived["mention_count"]))
            merged["first_delivery_id"] = ledger.get("first_delivery_id") or derived["first_delivery_id"]
            merged["first_delivered_at"] = ledger.get("first_delivered_at") or derived["first_delivered_at"]
        return merged
    return {**ledger, "source": "ledger"}


def receipt_state_for_delivery(delivery_id: str) -> Optional[Dict[str, Any]]:
    """Whether one concrete delivery is its recipient's first effective receipt.

    Consumers that schedule first-read/urgent reactions can call this (or
    compare ``delivery_id`` with ``first_effective_receipt``) so a duplicate
    arrival of the same version does not trigger a second first-read/reaction.
    """
    row = _delivery_row(delivery_id)
    if row is None:
        return None
    user = normalize_identity(row.get("to_player_id"))
    variant_id = str(row.get("variant_id") or "")
    receipt = first_effective_receipt(user, variant_id)
    first_id = str((receipt or {}).get("first_delivery_id") or "")
    return {
        "delivery_id": str(delivery_id),
        "user_id": user,
        "variant_id": variant_id,
        "is_first": bool(first_id and first_id == str(delivery_id)),
        "first_delivery_id": first_id or None,
        "first_delivered_at": (receipt or {}).get("first_delivered_at"),
        "mention_count": int((receipt or {}).get("mention_count") or 0),
    }


def natural_forward_dedupe_key(to_user: str, variant_id: str) -> str:
    return f"natural_forward:{normalize_identity(to_user)}:{str(variant_id)}"


def forward_edge_dedupe_key(edge_id: str) -> str:
    return f"forward_edge:{str(edge_id)}"


def _sender_hop(sender: str, variant_id: str) -> Dict[str, Any]:
    first = _first_delivery_row_for(sender, variant_id)
    if first is None:
        return {
            "via_delivery_id": None,
            "parent_edge_id": None,
            "next_depth": 1,
            "first_delivery": None,
        }
    weight = _edges_for_delivery(str(first.get("delivery_id") or ""))
    parent = weight[0] if weight else None
    next_depth = (int(parent.get("depth") or 0) if parent else 0) + 1
    return {
        "via_delivery_id": str(first.get("delivery_id") or ""),
        "parent_edge_id": str(parent.get("edge_id")) if parent else None,
        "next_depth": next_depth,
        "first_delivery": first,
    }


def _observable_scope(card_id: Optional[str], variant_id: Optional[str]) -> List[str]:
    if variant_id:
        return [str(variant_id)]
    conn = get_connection()
    if card_id:
        rows = conn.execute(
            "SELECT variant_id FROM news WHERE card_id = ? AND variant_id IS NOT NULL "
            "ORDER BY COALESCE(published_at, created_at) ASC, rowid ASC",
            (str(card_id),),
        ).fetchall()
        return [str(row["variant_id"]) for row in rows]
    found: set[str] = set()
    for table, column in (
        ("news_deliveries", "variant_id"),
        ("news_forward_edges", "variant_id"),
        ("news_natural_opportunities", "variant_id"),
        ("news_receipt_ledger", "variant_id"),
    ):
        try:
            rows = conn.execute(f"SELECT DISTINCT {column} FROM {table}").fetchall()
        except sqlite3.OperationalError:
            continue
        found.update(str(row[0]) for row in rows if row[0])
    ordered: List[tuple[str, str, int]] = []
    for vid in found:
        row = conn.execute(
            "SELECT variant_id, COALESCE(published_at, created_at, '') AS ts, rowid FROM news "
            "WHERE variant_id = ?",
            (vid,),
        ).fetchone()
        if row is not None:
            ordered.append((str(row["ts"] or ""), vid, int(row["rowid"])))
    return [vid for _, vid, _ in sorted(ordered)]


def source_observables(
    *, card_id: Optional[str] = None, variant_id: Optional[str] = None, now: Any = None
) -> Dict[str, Any]:
    """Read-only propagation/competition observables for balance-lab and audits.

    Internal coordinator-facing statistics (never an HTTP route): per-version
    reach/coverage, delivery/mention counts, first-receipt generations (0 =
    direct/seed receipt, N = Nth forward hop; taken from ``first_edge_id``),
    edge/natural-stop distributions, conflict readers and first-arrival wins.
    No primary text/author/truth is returned; ``text_fingerprint`` is a short
    SHA-256 prefix used only to tell versions apart.
    """
    flow_db.ensure_schema()
    now_dt = _now(now)
    scope = _observable_scope(card_id, variant_id)
    conn = get_connection()
    try:
        news_users_total = int(
            conn.execute("SELECT COUNT(*) FROM news_users").fetchone()[0]
        )
    except sqlite3.OperationalError:
        news_users_total = 0
    recipient_first: Dict[str, Dict[str, Dict[str, Any]]] = {}
    status_counts: Counter[str] = Counter()
    stop_reasons: Counter[str] = Counter()
    channel_counts: Counter[str] = Counter()
    edge_depth_totals: Counter[str] = Counter()
    generation_totals: Counter[str] = Counter()
    variants_out: List[Dict[str, Any]] = []
    total_deliveries = 0
    total_natural_edges = 0
    total_manual_edges = 0
    total_blocked_edges = 0
    scope_roots: List[str] = []
    scope_cards: List[str] = []
    for vid in scope:
        variant = news_db.get_variant(vid)
        if variant is None:
            continue
        ctx = source_context(variant, now=now_dt)
        scope_roots.append(ctx["root_variant_id"])
        scope_cards.append(str(variant.get("card_id") or ""))
        deliveries = conn.execute(
            "SELECT delivery_id, to_player_id, delivered_at FROM news_deliveries "
            "WHERE variant_id = ? ORDER BY delivered_at ASC, rowid ASC",
            (vid,),
        ).fetchall()
        receipts = {str(r["user_id"]): r for r in flow_db.list_receipts(variant_id=vid, limit=10000)}
        edges = flow_db.list_edges(variant_id=vid, limit=10000)
        edges_by_id = {str(e["edge_id"]): e for e in edges}
        edges_by_delivery = {str(e["delivery_id"]): e for e in edges if e.get("delivery_id")}
        opps = flow_db.list_opportunities(variant_id=vid, limit=10000)
        mentions_by_user: Counter[str] = Counter()
        first_at_by_user: Dict[str, str] = {}
        last_at_by_user: Dict[str, str] = {}
        for row in deliveries:
            user = normalize_identity(row["to_player_id"])
            at = str(row["delivered_at"] or "")
            mentions_by_user[user] += 1
            first_at_by_user.setdefault(user, at)
            last_at_by_user[user] = at
        users = sorted(mentions_by_user)
        gen_users: Dict[int, List[str]] = {}
        gen_first: Dict[int, str] = {}
        gen_last: Dict[int, str] = {}
        gen_edge_counts: Counter[int] = Counter()
        for edge in edges:
            if str(edge.get("status")) == "DELIVERED":
                gen_edge_counts[int(edge.get("depth") or 0)] += 1
        for user in users:
            ledger = receipts.get(user) or {}
            first_id = str(ledger.get("first_delivery_id") or "")
            first_at = str(ledger.get("first_delivered_at") or first_at_by_user.get(user) or "")
            first_edge = edges_by_id.get(str(ledger.get("first_edge_id") or "")) or edges_by_delivery.get(first_id)
            generation = int(first_edge.get("depth") or 0) if first_edge else 0
            gen_users.setdefault(generation, []).append(user)
            if first_at:
                gen_first[generation] = min(gen_first.get(generation, first_at), first_at)
                gen_last[generation] = max(gen_last.get(generation, first_at), first_at)
            recipient_first.setdefault(user, {})[vid] = {
                "first_delivered_at": first_at,
                "generation": generation,
                "mention_count": int(mentions_by_user[user]),
            }
        opp_status = Counter(str(o.get("status") or "").upper() for o in opps)
        opp_reasons = Counter(
            str(o.get("reason") or "")
            for o in opps
            if str(o.get("status") or "").upper() in {"SKIPPED", "EXPIRED", "BLOCKED", "CANCELLED"}
            and str(o.get("reason") or "")
        )
        status_counts.update(opp_status)
        stop_reasons.update(opp_reasons)
        variant_channels = Counter(str(e.get("channel") or "").upper() for e in edges)
        channel_counts.update(variant_channels)
        for depth, count in gen_edge_counts.items():
            edge_depth_totals[str(depth)] += count
        for generation, members in gen_users.items():
            generation_totals[str(generation)] += len(members)
        natural_edges = int(variant_channels.get("NATURAL", 0))
        manual_edges = int(variant_channels.get("MANUAL", 0))
        blocked_edges = sum(1 for e in edges if str(e.get("status")) == "BLOCKED")
        total_deliveries += len(deliveries)
        total_natural_edges += natural_edges
        total_manual_edges += manual_edges
        total_blocked_edges += blocked_edges
        text = str(variant.get("text") or "")
        variants_out.append(
            {
                "variant_id": vid,
                "card_id": str(variant.get("card_id") or ""),
                "root_variant_id": ctx["root_variant_id"],
                "parent_variant_id": variant.get("parent_variant_id"),
                "published_at": variant.get("published_at"),
                "root_published_at": ctx["root_published_at"],
                "natural_window_end": ctx["natural_window_end"],
                "mutation_depth": int(variant.get("mutation_depth") or 0),
                "is_rewritten": int(variant.get("mutation_depth") or 0) > 0,
                "text_fingerprint": hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
                "text_length": len(text),
                "deliveries": len(deliveries),
                "recipients": users,
                "recipient_count": len(users),
                "first_receipts": len(receipts) if receipts else len(users),
                "mentions_total": int(sum(mentions_by_user.values())),
                "mentions_per_recipient": {u: int(mentions_by_user[u]) for u in users},
                "first_delivered_at": min(first_at_by_user.values()) if first_at_by_user else None,
                "last_delivered_at": max(last_at_by_user.values()) if last_at_by_user else None,
                "edges": {
                    "total": len(edges),
                    "natural": natural_edges,
                    "manual": manual_edges,
                    "other": len(edges) - natural_edges - manual_edges,
                    "delivered": sum(1 for e in edges if str(e.get("status")) == "DELIVERED"),
                    "blocked": blocked_edges,
                    "by_depth": {str(k): int(v) for k, v in sorted(gen_edge_counts.items())},
                },
                "generations": {
                    str(generation): {
                        "count": len(members),
                        "recipients": sorted(members),
                        "first_delivered_at": gen_first.get(generation),
                        "last_delivered_at": gen_last.get(generation),
                        "delivered_edges": int(gen_edge_counts.get(generation, 0)),
                    }
                    for generation, members in sorted(gen_users.items())
                },
                "natural_opportunities": {
                    "total": len(opps),
                    "statuses": {str(k): int(v) for k, v in sorted(opp_status.items())},
                    "stop_reasons": {str(k): int(v) for k, v in sorted(opp_reasons.items())},
                    "willing": sum(1 for o in opps if int(o.get("willing") or 0) == 1),
                    "targets_sent": sum(int(o.get("target_count") or 0) for o in opps),
                },
            }
        )
    all_recipients = sorted(recipient_first)
    conflict_readers = sorted(u for u, by_variant in recipient_first.items() if len(by_variant) > 1)
    first_wins: Counter[str] = Counter()
    conflict_wins: Counter[str] = Counter()
    for user, by_variant in recipient_first.items():
        ordered = sorted(
            by_variant.items(),
            key=lambda item: (str(item[1].get("first_delivered_at") or ""), str(item[0])),
        )
        if not ordered:
            continue
        first_wins[str(ordered[0][0])] += 1
        if len(ordered) > 1:
            conflict_wins[str(ordered[0][0])] += 1
    return {
        "ok": True,
        "schema": "news_flow.observables.v1",
        "view": "SOURCE_OBSERVABLES",
        "now": _iso(now_dt),
        "scope": {"card_id": card_id, "variant_id": variant_id, "variant_ids": scope},
        "source_group": scope_cards[0] if scope_cards else (str(card_id) if card_id else None),
        "root_variant_ids": sorted(set(scope_roots)),
        "variant_count": len(variants_out),
        "variants": variants_out,
        "recipients": all_recipients,
        "recipient_count": len(all_recipients),
        "news_users_total": news_users_total,
        "coverage_ratio": round(len(all_recipients) / news_users_total, 4) if news_users_total else 0.0,
        "conflict_readers": conflict_readers,
        "has_conflict": bool(conflict_readers),
        "has_multiple_versions": len(variants_out) > 1,
        "first_variant_wins": {str(k): int(v) for k, v in sorted(first_wins.items())},
        "conflict_first_variant_wins": {str(k): int(v) for k, v in sorted(conflict_wins.items())},
        "deliveries_total": total_deliveries,
        "edges": {
            "natural": total_natural_edges,
            "manual": total_manual_edges,
            "blocked": total_blocked_edges,
            "delivered_by_generation": {str(k): int(v) for k, v in sorted(edge_depth_totals.items())},
        },
        "generation_totals": {str(k): int(v) for k, v in sorted(generation_totals.items())},
        "natural_stop": {
            "statuses": {str(k): int(v) for k, v in sorted(status_counts.items())},
            "reasons": {str(k): int(v) for k, v in sorted(stop_reasons.items())},
        },
        "notes": {
            "generation": "0=direct/seed receipt; N=first receipt delivered by an N-hop forward edge",
            "coverage_ratio": "distinct recipients across scope / news_users_total",
            "natural_stop": "natural opportunity statuses and non-send reasons (NOT_WILLING/NO_TARGETS/...)",
            "first_variant_wins": "per reader, which variant was received first (arrival race)",
        },
    }


__all__ = [
    "KIND_FORWARD",
    "KIND_DELIVER",
    "NATURAL_PROBABILITY_ENV",
    "NATURAL_ALLOW_PRIVATE_ENV",
    "NATURAL_ALLOW_PROTECTED_MARKET_ENV",
    "NATURAL_FORWARD_PLAYERS_ENV",
    "NATURAL_FALLBACK_ENV",
    "NATURAL_TARGETS_MIN_ENV",
    "NATURAL_TARGETS_MAX_ENV",
    "NATURAL_MAX_DEPTH_ENV",
    "NATURAL_MAX_EDGES_ENV",
    "NATURAL_RESTRICTED_REASONS_ENV",
    "FLOW_SEED_ENV",
    "FORWARD_MAX_TARGETS_ENV",
    "FORWARD_FOLLOWERS_LIMIT_ENV",
    "DEFAULT_NATURAL_PROBABILITY",
    "DEFAULT_TARGETS_MIN",
    "DEFAULT_TARGETS_MAX",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_EDGES_PER_VARIANT",
    "DEFAULT_FORWARD_MAX_TARGETS",
    "DEFAULT_RESTRICTED_REASONS",
    "RESTRICTED_CARD_TAGS",
    "NewsFlowError",
    "natural_window_seconds",
    "natural_forward_probability",
    "natural_targets_range",
    "max_natural_depth",
    "max_natural_edges_per_variant",
    "forward_max_targets",
    "forward_followers_limit",
    "source_context",
    "material_restriction",
    "natural_material_block",
    "first_effective_receipt",
    "receipt_state_for_delivery",
    "natural_forward_dedupe_key",
    "forward_edge_dedupe_key",
    "source_observables",
]
