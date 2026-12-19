"""System/plot card guidance for cheap counterparty reactions (设计 21 §十).

Authored cards may predefine cheap, typical behaviour for counterparties such
as the market maker or retail bots (widen the spread for a few rounds, focus
on a sector, chase a visible claim, buy the wrong similar-named company).
Those reactions are ordinary deterministic rules: no model call, no fill price
and no guaranteed fill.

Trust chain (and why a player cannot copy it):

* ``success_criteria.system_guidance`` only counts when the card belongs to the
  room's *frozen* world-template snapshot and the runtime variant was allocated
  by the trusted scenario tick.  Card kind, tags, owner, publisher string,
  request payload and parent IDs are never sufficient.
* ``register_issued_guidance`` is called by the scenario tick inside the same
  database transaction as the runtime variant emission, so a crash/retry
  either commits both or neither.  Registration is idempotent and immutable for
  one ``(card_id, variant_id)``: a later snapshot reload cannot add new
  privileges to an already-issued version.
* A reaction only fires when the target role actually received the exact
  variant (a delivery row for that account, or a real public broadcast for the
  market maker), while the guidance has not expired, and while its bounded
  rounds are not exhausted.  Re-delivery, verbatim forwards and replays cannot
  stack because consumption is recorded per ``(issuance_id, account_id)``.
* Player rewrites/copies create different variant or card IDs, so they never
  inherit the privileged behaviour.  Their visible claim still reaches
  ordinary readers through the normal reader-view rules.
* Guidance never carries direction, target price, fill guarantee, hidden
  truth, plot outcome or writer risk rolls; direction always comes from the
  reader-visible view.
"""
from __future__ import annotations

import json
import hashlib
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from uuid import NAMESPACE_URL, uuid5

from ifrontier.core.logger import get_logger
from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.db import (
    get_connection,
    is_transaction_active,
    room_id_var,
    transaction,
)

_log = get_logger(__name__)

GUIDANCE_KEY = "system_guidance"
GUIDANCE_ISSUED_EVENT = "market.guidance_issued"

_NS = uuid5(NAMESPACE_URL, "ifrontier.system-guidance")

ROLE_MM = "market_maker"
ROLE_TRADER = "trader"
ROLE_RETAIL = "retail"
ROLE_INSTITUTION = "institution"
BOT_ROLES = frozenset({ROLE_TRADER, ROLE_RETAIL, ROLE_INSTITUTION})
_ROLE_ALIASES = {
    "market_maker": ROLE_MM,
    "market-maker": ROLE_MM,
    "mm": ROLE_MM,
    "trader": ROLE_TRADER,
    "bot": ROLE_TRADER,
    "any": ROLE_TRADER,
    "retail": ROLE_RETAIL,
    "retail_chase": ROLE_RETAIL,
    "retail-chase": ROLE_RETAIL,
    "institution": ROLE_INSTITUTION,
}
MM_DECISIONS = frozenset({"widen_spread", "focus"})
BOT_DECISIONS = frozenset({"chase", "wrong_symbol", "contrarian"})

_ALLOWED_TOP = frozenset({"id", "targets", "note"})
_ALLOWED_TARGET = frozenset(
    {
        "role",
        "decision",
        "audience",
        "symbols",
        "target_symbol",
        "focus_symbols",
        "focus_sector",
        "spread_multiplier",
        "size_multiplier",
        "rounds",
        "ttl_seconds",
        "cohort_id",
        "bot_id",
        "account_id",
        "note",
    }
)

DEFAULT_TTL_SECONDS = 1800
MAX_TARGETS = 16
MAX_ROUNDS = 50
MAX_SYMBOLS = 20

_ISSUANCE_COLUMNS = (
    "issuance_id, guidance_id, target_index, card_id, variant_id, role, "
    "decision, config_json, issued_at, expires_at, max_rounds, "
    "snapshot_package_hash, created_at"
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _as_utc(value: Any, *, name: str = "time") -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError(f"invalid {name}") from exc
    else:
        raise ValueError(f"invalid {name}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _now_dt(now: Any = None) -> datetime:
    if now is None:
        from ifrontier.services.game_time import economic_now

        return economic_now()
    return _as_utc(now, name="now")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _clean_symbol(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    symbol = value.strip().upper()
    if not symbol or len(symbol) > 32 or any(ch.isspace() for ch in symbol):
        return None
    return symbol


def _symbol_list(value: Any, *, field: str, errors: List[str]) -> Tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        errors.append(f"{field} must be a list of symbols")
        return ()
    out: List[str] = []
    for item in value:
        symbol = _clean_symbol(item)
        if symbol is None:
            errors.append(f"{field} contains an invalid symbol")
            continue
        if symbol not in out:
            out.append(symbol)
    if len(out) > MAX_SYMBOLS:
        errors.append(f"{field} has more than {MAX_SYMBOLS} symbols")
        out = out[:MAX_SYMBOLS]
    return tuple(out)


def _bounded_float(
    value: Any,
    *,
    field: str,
    default: float,
    low: float,
    high: float,
    errors: List[str],
) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        errors.append(f"{field} must be a number")
        return default
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        errors.append(f"{field} must be finite")
        return default
    if number < low or number > high:
        errors.append(f"{field} must be within {low}..{high}")
        return default
    return number


def _bounded_int(
    value: Any,
    *,
    field: str,
    default: int,
    low: int,
    high: int,
    errors: List[str],
) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        errors.append(f"{field} must be an integer")
        return default
    if value < low or value > high:
        errors.append(f"{field} must be within {low}..{high}")
        return default
    return int(value)


# ---------------------------------------------------------------------------
# Authored target schema
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GuidanceTarget:
    role: str
    decision: str
    audience: str
    symbols: Tuple[str, ...]
    target_symbol: Optional[str]
    focus_symbols: Tuple[str, ...]
    focus_sector: Optional[str]
    spread_multiplier: float
    size_multiplier: float
    rounds: int
    ttl_seconds: int
    cohort_id: Optional[str]
    bot_id: Optional[str]
    account_id: Optional[str]
    note: str

    def to_config(self) -> Dict[str, Any]:
        return {
            "role": self.role,
            "decision": self.decision,
            "audience": self.audience,
            "symbols": list(self.symbols),
            "target_symbol": self.target_symbol,
            "focus_symbols": list(self.focus_symbols),
            "focus_sector": self.focus_sector,
            "spread_multiplier": self.spread_multiplier,
            "size_multiplier": self.size_multiplier,
            "rounds": self.rounds,
            "ttl_seconds": self.ttl_seconds,
            "cohort_id": self.cohort_id,
            "bot_id": self.bot_id,
            "account_id": self.account_id,
            "note": self.note,
        }


def _parse_target(raw: Any, index: int) -> Tuple[Optional[GuidanceTarget], List[str]]:
    errors: List[str] = []
    prefix = f"targets[{index}]"
    if not isinstance(raw, dict):
        return None, [f"{prefix} must be an object"]
    unknown = sorted(set(raw.keys()) - _ALLOWED_TARGET)
    if unknown:
        # Strict allow-list: this is how price/fill/truth fields are rejected.
        return None, [f"{prefix} has unsupported field(s): {unknown}"]

    raw_role = raw.get("role")
    if not isinstance(raw_role, str) or not raw_role.strip():
        return None, [f"{prefix}.role is required"]
    role = _ROLE_ALIASES.get(raw_role.strip().lower())
    if role is None:
        return None, [f"{prefix}.role {raw_role!r} is not supported"]

    raw_decision = raw.get("decision")
    if raw_decision is None:
        decision = "widen_spread" if role == ROLE_MM else "chase"
    elif isinstance(raw_decision, str) and raw_decision.strip():
        decision = raw_decision.strip().lower()
    else:
        errors.append(f"{prefix}.decision must be a non-empty string")
        decision = "widen_spread" if role == ROLE_MM else "chase"
    allowed = MM_DECISIONS if role == ROLE_MM else BOT_DECISIONS
    if decision not in allowed:
        errors.append(f"{prefix}.decision {decision!r} is not supported for role {role}")

    audience = raw.get("audience", "public")
    if not isinstance(audience, str) or audience.strip().lower() not in {"public", "private"}:
        errors.append(f"{prefix}.audience must be 'public' or 'private'")
        audience = "public"
    audience = audience.strip().lower()

    symbols = _symbol_list(raw.get("symbols"), field=f"{prefix}.symbols", errors=errors)
    focus_symbols = _symbol_list(
        raw.get("focus_symbols"), field=f"{prefix}.focus_symbols", errors=errors
    )

    target_symbol: Optional[str] = None
    if raw.get("target_symbol") is not None:
        target_symbol = _clean_symbol(raw.get("target_symbol"))
        if target_symbol is None:
            errors.append(f"{prefix}.target_symbol must be a valid symbol")

    focus_sector: Optional[str] = None
    if raw.get("focus_sector") is not None:
        if not isinstance(raw.get("focus_sector"), str) or not raw["focus_sector"].strip():
            errors.append(f"{prefix}.focus_sector must be a non-empty string")
        else:
            focus_sector = raw["focus_sector"].strip().upper()

    spread_default = 2.0 if decision == "widen_spread" else 1.0
    if role != ROLE_MM and raw.get("spread_multiplier") is not None:
        errors.append(f"{prefix}.spread_multiplier is only valid for market_maker")
    spread_multiplier = _bounded_float(
        raw.get("spread_multiplier"),
        field=f"{prefix}.spread_multiplier",
        default=spread_default if role == ROLE_MM else 1.0,
        low=1.0,
        high=5.0,
        errors=errors,
    )
    size_default = 0.5 if (role == ROLE_MM and decision == "widen_spread") else 1.0
    size_multiplier = _bounded_float(
        raw.get("size_multiplier"),
        field=f"{prefix}.size_multiplier",
        default=size_default,
        low=0.05,
        high=5.0,
        errors=errors,
    )
    rounds = _bounded_int(
        raw.get("rounds"),
        field=f"{prefix}.rounds",
        default=1,
        low=1,
        high=MAX_ROUNDS,
        errors=errors,
    )
    ttl_seconds = _bounded_int(
        raw.get("ttl_seconds"),
        field=f"{prefix}.ttl_seconds",
        default=DEFAULT_TTL_SECONDS,
        low=1,
        high=86400,
        errors=errors,
    )

    if role == ROLE_MM:
        if target_symbol is not None:
            errors.append(f"{prefix}.target_symbol is only valid for trader roles")
        if decision == "widen_spread":
            if target_symbol or focus_symbols or focus_sector:
                errors.append(
                    f"{prefix}: use 'symbols' for widen_spread; focus fields belong to 'focus'"
                )
        elif decision == "focus":
            if not focus_symbols and not focus_sector:
                errors.append(f"{prefix}: focus requires focus_symbols or focus_sector")
            if raw.get("symbols"):
                errors.append(f"{prefix}: focus uses focus_symbols/focus_sector, not symbols")
    else:
        if raw.get("focus_symbols") is not None or raw.get("focus_sector") is not None:
            errors.append(f"{prefix}: focus fields are only valid for market_maker")
        if decision == "wrong_symbol" and target_symbol is None:
            errors.append(f"{prefix}: wrong_symbol requires target_symbol")
        if raw.get("rounds") is not None and rounds != 1:
            errors.append(f"{prefix}: rounds is only valid for market_maker")

    filters: Dict[str, Optional[str]] = {}
    for field in ("cohort_id", "bot_id", "account_id"):
        value = raw.get(field)
        if value is None:
            filters[field] = None
            continue
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{prefix}.{field} must be a non-empty string")
            filters[field] = None
        else:
            filters[field] = value.strip()

    note = raw.get("note", "")
    if note is None:
        note = ""
    if not isinstance(note, str):
        errors.append(f"{prefix}.note must be a string")
        note = ""
    note = note.strip()[:500]

    if errors:
        return None, errors
    return (
        GuidanceTarget(
            role=role,
            decision=decision,
            audience=audience,
            symbols=symbols,
            target_symbol=target_symbol,
            focus_symbols=focus_symbols,
            focus_sector=focus_sector,
            spread_multiplier=spread_multiplier,
            size_multiplier=size_multiplier,
            rounds=rounds,
            ttl_seconds=ttl_seconds,
            cohort_id=filters["cohort_id"],
            bot_id=filters["bot_id"],
            account_id=filters["account_id"],
            note=note,
        ),
        [],
    )


def parse_system_guidance(raw: Any) -> Tuple[List[GuidanceTarget], List[str]]:
    """Validate authored ``success_criteria.system_guidance``.

    Returns ``(targets, errors)``.  Invalid targets are dropped; unknown fields
    are rejected instead of silently ignored so a price/fill/truth field can
    never be smuggled through the guidance channel.
    """
    if raw is None:
        return [], []
    errors: List[str] = []
    if not isinstance(raw, dict):
        return [], ["system_guidance must be an object"]
    unknown = sorted(set(raw.keys()) - _ALLOWED_TOP)
    if unknown:
        return [], [f"system_guidance has unsupported field(s): {unknown}"]
    guidance_id = raw.get("id", "guidance")
    if not isinstance(guidance_id, str) or not guidance_id.strip():
        errors.append("system_guidance.id must be a non-empty string")
    raw_targets = raw.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        errors.append("system_guidance.targets must be a non-empty list")
        return [], errors
    if len(raw_targets) > MAX_TARGETS:
        errors.append(f"system_guidance.targets has more than {MAX_TARGETS} entries")
        raw_targets = raw_targets[:MAX_TARGETS]
    targets: List[GuidanceTarget] = []
    for index, item in enumerate(raw_targets):
        target, target_errors = _parse_target(item, index)
        errors.extend(target_errors)
        if target is not None:
            targets.append(target)
    return targets, errors


# ---------------------------------------------------------------------------
# Schema (room database, additive)
# ---------------------------------------------------------------------------


def ensure_guidance_schema() -> None:
    conn = get_connection()
    # Individual statements (not ``executescript``) so this stays safe inside
    # the scenario tick's variant-emit transaction: sqlite3's executescript
    # implicitly COMMITs any open transaction.
    statements = (
        """
        CREATE TABLE IF NOT EXISTS system_guidance_issuances (
            issuance_id TEXT PRIMARY KEY,
            guidance_id TEXT NOT NULL,
            target_index INTEGER NOT NULL,
            card_id TEXT NOT NULL,
            variant_id TEXT NOT NULL,
            role TEXT NOT NULL,
            decision TEXT NOT NULL,
            config_json TEXT NOT NULL,
            issued_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            max_rounds INTEGER NOT NULL DEFAULT 1,
            snapshot_package_hash TEXT,
            created_at TEXT NOT NULL
        )
        """,
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_sgi_variant_target "
        "ON system_guidance_issuances(card_id, variant_id, guidance_id, target_index)",
        "CREATE INDEX IF NOT EXISTS idx_sgi_variant "
        "ON system_guidance_issuances(variant_id)",
        "CREATE INDEX IF NOT EXISTS idx_sgi_role "
        "ON system_guidance_issuances(role, expires_at)",
        """
        CREATE TABLE IF NOT EXISTS system_guidance_state (
            issuance_id TEXT NOT NULL,
            account_id TEXT NOT NULL,
            rounds_used INTEGER NOT NULL DEFAULT 0,
            first_applied_at TEXT NOT NULL,
            last_applied_at TEXT NOT NULL,
            PRIMARY KEY (issuance_id, account_id)
        )
        """,
    )
    for statement in statements:
        conn.execute(statement)
    if not is_transaction_active():
        try:
            conn.commit()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Issuance binding
# ---------------------------------------------------------------------------


def _snapshot_card(room_id: str, card_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Read the room's frozen snapshot row without opening/committing anything.

    Deliberately a plain SELECT on the current connection: the registration
    runs inside the variant-emit transaction, and ``world_template_room``'s
    helpers run DDL/commit which must not fire mid-transaction.
    """
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT snapshot_json, package_hash FROM room_world_template_snapshot "
            "WHERE room_id = ? LIMIT 1",
            (str(room_id),),
        ).fetchone()
    except sqlite3.OperationalError:
        return None, None
    if row is None:
        return None, None
    try:
        snapshot = json.loads(row["snapshot_json"] or "{}")
    except Exception:
        return None, None
    if not isinstance(snapshot, dict):
        return None, None
    snapshot.setdefault("package_hash", str(row["package_hash"] or ""))
    for card in snapshot.get("cards") or []:
        if str(card.get("card_id") or "") == str(card_id):
            return snapshot, card
    return snapshot, None


def _row_to_issuance(row: Any) -> Dict[str, Any]:
    data = dict(row)
    try:
        config = json.loads(data.get("config_json") or "{}")
    except Exception:
        config = {}
    return {
        "issuance_id": str(data.get("issuance_id") or ""),
        "guidance_id": str(data.get("guidance_id") or ""),
        "target_index": int(data.get("target_index") or 0),
        "card_id": str(data.get("card_id") or ""),
        "variant_id": str(data.get("variant_id") or ""),
        "role": str(data.get("role") or ""),
        "decision": str(data.get("decision") or ""),
        "config": config,
        "issued_at": str(data.get("issued_at") or ""),
        "expires_at": str(data.get("expires_at") or ""),
        "max_rounds": int(data.get("max_rounds") or 1),
        "snapshot_package_hash": str(data.get("snapshot_package_hash") or ""),
        "created_at": str(data.get("created_at") or ""),
    }


def list_guidance_issuances(
    *,
    variant_id: Optional[str] = None,
    card_id: Optional[str] = None,
    role: Optional[str] = None,
) -> List[Dict[str, Any]]:
    # Read-only path: no DDL, no commit.  A room that never issued guidance
    # simply has no table yet and reports an empty list.
    conn = get_connection()
    clauses: List[str] = []
    params: List[Any] = []
    if variant_id is not None:
        clauses.append("variant_id = ?")
        params.append(str(variant_id))
    if card_id is not None:
        clauses.append("card_id = ?")
        params.append(str(card_id))
    if role is not None:
        clauses.append("role = ?")
        params.append(str(role))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    try:
        rows = conn.execute(
            f"SELECT {_ISSUANCE_COLUMNS} FROM system_guidance_issuances{where} "
            "ORDER BY issued_at ASC, target_index ASC, rowid ASC",
            tuple(params),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [_row_to_issuance(row) for row in rows]


def register_issued_guidance(
    *,
    card: Any,
    variant_id: str,
    issued_at: Any,
    event_store: Any = None,
    room_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Bind authored guidance to the exact runtime variant at trusted issue time.

    Must be called by the scenario tick inside the variant-emit transaction.
    Returns the issuance rows bound to this variant (existing rows on replay).
    """
    from ifrontier.domain.events.envelope import EventEnvelopeJson

    issued_dt = _as_utc(issued_at, name="issued_at")
    card_id = str(getattr(card, "card_id", "") or "")
    if not card_id or not variant_id:
        return []
    ensure_guidance_schema()

    variant = news_db.get_variant(str(variant_id))
    if variant is None or str(variant.get("card_id") or "") != card_id:
        return []
    # The exact original issuance only: no derived/rewritten version.
    if str(variant.get("parent_variant_id") or "").strip():
        return []
    if int(variant.get("mutation_depth") or 0) != 0:
        return []
    publisher = str(getattr(card, "publisher_id", "") or "system")
    if str(variant.get("author_id") or "") != publisher:
        return []

    # Immutable per variant: a reload cannot add new privileges to a version
    # that was already issued.  Replays return the existing binding.
    existing = list_guidance_issuances(variant_id=str(variant_id))
    if existing:
        return existing

    room = str(room_id or room_id_var.get() or "")
    snapshot, snapshot_card = _snapshot_card(room, card_id)
    if snapshot_card is None:
        _log.info(
            "system guidance skipped: card %s is not in room %s frozen snapshot",
            card_id,
            room,
        )
        return []
    raw = (snapshot_card.get("success_criteria") or {}).get(GUIDANCE_KEY)
    if raw is None:
        return []
    targets, errors = parse_system_guidance(raw)
    if errors:
        _log.warning("system guidance for card %s has invalid entries: %s", card_id, errors[:5])
    if not targets:
        return []

    guidance_id = str(raw.get("id") or "guidance").strip() or "guidance"
    package_hash = str((snapshot or {}).get("package_hash") or "")
    created_iso = _iso(issued_dt)
    rows: List[Dict[str, Any]] = []
    with transaction() as conn:
        for index, target in enumerate(targets):
            issuance_id = str(uuid5(_NS, f"{card_id}|{variant_id}|{guidance_id}|{index}"))
            expires_at = _iso(issued_dt + timedelta(seconds=target.ttl_seconds))
            max_rounds = target.rounds if target.role == ROLE_MM else 1
            config_json = json.dumps(
                {
                    "guidance_id": guidance_id,
                    "target_index": index,
                    **target.to_config(),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            conn.execute(
                "INSERT OR IGNORE INTO system_guidance_issuances("
                "issuance_id, guidance_id, target_index, card_id, variant_id, role, "
                "decision, config_json, issued_at, expires_at, max_rounds, "
                "snapshot_package_hash, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    issuance_id,
                    guidance_id,
                    index,
                    card_id,
                    str(variant_id),
                    target.role,
                    target.decision,
                    config_json,
                    created_iso,
                    expires_at,
                    max_rounds,
                    package_hash,
                    created_iso,
                ),
            )
            row = conn.execute(
                f"SELECT {_ISSUANCE_COLUMNS} FROM system_guidance_issuances "
                "WHERE issuance_id = ?",
                (issuance_id,),
            ).fetchone()
            if row is None:
                continue
            item = _row_to_issuance(row)
            rows.append(item)
            if event_store is not None:
                event = EventEnvelopeJson(
                    event_id=uuid5(_NS, f"issued-event|{issuance_id}"),
                    event_type=GUIDANCE_ISSUED_EVENT,
                    occurred_at=issued_dt,
                    correlation_id=None,
                    causation_id=None,
                    actor={"agent_id": "system-guidance"},
                    payload={
                        "issuance_id": issuance_id,
                        "guidance_id": guidance_id,
                        "card_id": card_id,
                        "variant_id": str(variant_id),
                        "role": target.role,
                        "decision": target.decision,
                        "expires_at": expires_at,
                        "max_rounds": max_rounds,
                        "snapshot_package_hash": package_hash,
                    },
                )
                event_store.append(event)
    return rows


# ---------------------------------------------------------------------------
# Observation and expiry
# ---------------------------------------------------------------------------


def _is_expired(issuance: Dict[str, Any], now: datetime) -> bool:
    try:
        expires = _as_utc(issuance.get("expires_at"), name="expires_at")
    except Exception:
        return True
    return now >= expires


def active_guidance_for_variant(
    variant_id: str, *, now: Any = None
) -> List[Dict[str, Any]]:
    now_dt = _now_dt(now)
    return [
        item
        for item in list_guidance_issuances(variant_id=str(variant_id))
        if not _is_expired(item, now_dt)
    ]


def delivery_observation(variant_id: str, account_id: str) -> Optional[Dict[str, Any]]:
    """Earliest actual delivery row of this exact variant to this account."""
    if not variant_id or not account_id:
        return None
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT delivery_id, card_id, variant_id, to_player_id, from_actor_id, "
            "visibility_level, delivery_reason, delivered_at "
            "FROM news_deliveries WHERE variant_id = ? AND lower(to_player_id) = lower(?) "
            "ORDER BY rowid ASC LIMIT 1",
            (str(variant_id), str(account_id)),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return dict(row) if row is not None else None


def public_observation(variant_id: str) -> Optional[Dict[str, Any]]:
    """First persisted public broadcast event for this exact variant."""
    if not variant_id:
        return None
    conn = get_connection()
    try:
        try:
            rows = conn.execute(
                "SELECT event_id, occurred_at, payload_json FROM events "
                "WHERE event_type IN ('news.broadcasted', 'EventType.NEWS_BROADCASTED') "
                "AND json_extract(payload_json, '$.variant_id') = ? "
                "ORDER BY rowid ASC LIMIT 1",
                (str(variant_id),),
            ).fetchall()
        except sqlite3.OperationalError:
            # JSON1 may be unavailable on an old SQLite build: scan safely.
            rows = conn.execute(
                "SELECT event_id, occurred_at, payload_json FROM events "
                "WHERE event_type IN ('news.broadcasted', 'EventType.NEWS_BROADCASTED') "
                "ORDER BY rowid ASC"
            ).fetchall()
    except sqlite3.OperationalError:
        return None
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except Exception:
            continue
        if str(payload.get("variant_id") or "") != str(variant_id):
            continue
        try:
            occurred_at = str(row["occurred_at"] or "")
        except Exception:
            occurred_at = ""
        return {
            "event_id": str(row["event_id"] or ""),
            "occurred_at": occurred_at,
            "channel": str(payload.get("channel") or ""),
            "delivered_count": int(payload.get("delivered_count") or 0),
        }
    return None


def market_maker_observation(
    issuance: Dict[str, Any], *, account_id: str
) -> Optional[Dict[str, Any]]:
    """How the market maker role observed this exact variant.

    Public broadcasts are public observation.  A ``private`` audience target
    additionally requires an actual delivery row to the market-maker account.
    """
    target = issuance.get("config") or {}
    audience = str(target.get("audience") or "public").lower()
    delivery = delivery_observation(issuance["variant_id"], account_id)
    if delivery is not None:
        return {"kind": "delivery", **delivery}
    if audience == "private":
        return None
    public = public_observation(issuance["variant_id"])
    if public is not None:
        return {"kind": "public_broadcast", **public}
    return None


# ---------------------------------------------------------------------------
# Role matching
# ---------------------------------------------------------------------------


def bot_role_matches(target: Dict[str, Any], *, persona: str) -> bool:
    role = str(target.get("role") or "")
    if role == ROLE_MM:
        return False
    if role == ROLE_TRADER:
        return True
    return role == str(persona or "")


def bot_target_matches(
    issuance: Dict[str, Any],
    *,
    cohort_id: str,
    bot_id: str,
    account_id: str,
    persona: str,
) -> bool:
    target = issuance.get("config") or {}
    if not bot_role_matches(target, persona=persona):
        return False
    if target.get("cohort_id") and str(target["cohort_id"]) != str(cohort_id):
        return False
    if target.get("bot_id") and str(target["bot_id"]) != str(bot_id):
        return False
    if target.get("account_id") and str(target["account_id"]).lower() != str(account_id).lower():
        return False
    return True


def mm_target_matches(issuance: Dict[str, Any], *, account_id: str) -> bool:
    target = issuance.get("config") or {}
    if str(target.get("role") or "") != ROLE_MM:
        return False
    filter_account = target.get("account_id")
    if filter_account and str(filter_account).lower() != str(account_id).lower():
        return False
    return True


# ---------------------------------------------------------------------------
# Consumption ledger (once-only for bots, bounded rounds for market maker)
# ---------------------------------------------------------------------------


def guidance_state(issuance_id: str, account_id: str) -> Optional[Dict[str, Any]]:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT issuance_id, account_id, rounds_used, first_applied_at, last_applied_at "
            "FROM system_guidance_state WHERE issuance_id = ? AND account_id = ?",
            (str(issuance_id), str(account_id)),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return dict(row) if row is not None else None


def guidance_remaining(issuance: Dict[str, Any], account_id: str) -> int:
    state = guidance_state(issuance["issuance_id"], account_id)
    used = int(state.get("rounds_used") or 0) if state else 0
    return max(0, int(issuance.get("max_rounds") or 1) - used)


def consume_guidance(issuance_id: str, account_id: str, *, now: Any = None) -> bool:
    """Atomically use one round of one issuance for one role account."""
    now_dt = _now_dt(now)
    now_iso = _iso(now_dt)
    ensure_guidance_schema()
    with transaction() as conn:
        issuance_row = conn.execute(
            "SELECT max_rounds, expires_at FROM system_guidance_issuances WHERE issuance_id = ?",
            (str(issuance_id),),
        ).fetchone()
        if issuance_row is None:
            return False
        try:
            if now_dt >= _as_utc(issuance_row["expires_at"], name="expires_at"):
                return False
        except Exception:
            return False
        max_rounds = max(1, int(issuance_row["max_rounds"] or 1))
        state = conn.execute(
            "SELECT rounds_used FROM system_guidance_state WHERE issuance_id = ? AND account_id = ?",
            (str(issuance_id), str(account_id)),
        ).fetchone()
        if state is None:
            try:
                conn.execute(
                    "INSERT INTO system_guidance_state(issuance_id, account_id, rounds_used, "
                    "first_applied_at, last_applied_at) VALUES (?, ?, 1, ?, ?)",
                    (str(issuance_id), str(account_id), now_iso, now_iso),
                )
            except sqlite3.IntegrityError:
                cur = conn.execute(
                    "UPDATE system_guidance_state SET rounds_used = rounds_used + 1, "
                    "last_applied_at = ? WHERE issuance_id = ? AND account_id = ? "
                    "AND rounds_used < ?",
                    (now_iso, str(issuance_id), str(account_id), max_rounds),
                )
                return (cur.rowcount or 0) > 0
            return True
        used = int(state["rounds_used"] or 0)
        if used >= max_rounds:
            return False
        cur = conn.execute(
            "UPDATE system_guidance_state SET rounds_used = rounds_used + 1, last_applied_at = ? "
            "WHERE issuance_id = ? AND account_id = ? AND rounds_used < ?",
            (now_iso, str(issuance_id), str(account_id), max_rounds),
        )
        return (cur.rowcount or 0) > 0


def describe_issuance(issuance: Dict[str, Any], account_id: str) -> Dict[str, Any]:
    """Compact, non-secret explanation view of one binding for one account."""
    state = guidance_state(issuance["issuance_id"], account_id)
    return {
        "issuance_id": issuance["issuance_id"],
        "guidance_id": issuance["guidance_id"],
        "card_id": issuance["card_id"],
        "variant_id": issuance["variant_id"],
        "role": issuance["role"],
        "decision": issuance["decision"],
        "issued_at": issuance["issued_at"],
        "expires_at": issuance["expires_at"],
        "max_rounds": issuance["max_rounds"],
        "rounds_used": int(state.get("rounds_used") or 0) if state else 0,
        "remaining_rounds": guidance_remaining(issuance, account_id),
        "snapshot_package_hash": issuance.get("snapshot_package_hash") or "",
        "authority": "room_scenario_snapshot",
    }


# ---------------------------------------------------------------------------
# M1 delayed guidance availability (market-bots)
# ---------------------------------------------------------------------------

def _mm_delay_bounds() -> Tuple[float, float]:
    try:
        lo = float(os.getenv("IF_NEWS_MM_GUIDANCE_DELAY_MIN") or 8.0)
    except Exception:
        lo = 8.0
    try:
        hi = float(os.getenv("IF_NEWS_MM_GUIDANCE_DELAY_MAX") or 15.0)
    except Exception:
        hi = 15.0
    lo = max(0.0, lo)
    hi = max(lo, hi)
    return lo, hi


def _mm_delay_seed_unit(*, issuance_id: str, account_id: str, variant_id: str) -> float:
    raw = "|".join(
        [
            "mm-guidance-delay",
            str(room_id_var.get() or ""),
            str(issuance_id or ""),
            str(account_id or ""),
            str(variant_id or ""),
        ]
    )
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def mm_guidance_delay_seconds(
    issuance_id: str, account_id: str, *, variant_id: str = ""
) -> float:
    """Deterministic 8-15s delay from actual receipt; 0 in legacy mode.

    The value is a pure function of the room/issuance/account, so a paused or
    restarted process cannot resample it; it is persisted implicitly through
    these stable identifiers and re-derived identically.
    """
    try:
        from ifrontier.services.commonbot_context import timing_mode_is_legacy

        if timing_mode_is_legacy():
            return 0.0
    except Exception:
        pass
    lo, hi = _mm_delay_bounds()
    roll = _mm_delay_seed_unit(
        issuance_id=str(issuance_id), account_id=str(account_id), variant_id=str(variant_id)
    )
    return round(lo + roll * (hi - lo), 3)


def _mm_observation_at(observation: Dict[str, Any]) -> Optional[datetime]:
    for key in ("delivered_at", "occurred_at"):
        raw = observation.get(key)
        if raw:
            try:
                return _as_utc(raw, name=key)
            except Exception:
                continue
    return None


def mm_guidance_availability(
    issuance: Dict[str, Any], *, account_id: str, now: Any = None
) -> Dict[str, Any]:
    """Whether one MM guidance issuance may be applied at this quote round.

    The action becomes available at ``actual observation time + deterministic
    delay`` (8-15s timed; 0 legacy).  Before that it is ``GUIDANCE_NOT_YET_DUE``
    and is never consumed.  At/after expiry it is ``GUIDANCE_EXPIRED`` with
    ``missed=True``; a paused room simply stops the clock, and a restart
    re-derives the same observation time/delay from persisted rows.
    """

    now_dt = _now_dt(now)
    target = issuance.get("config") or {}
    base = {
        "issuance_id": issuance.get("issuance_id"),
        "guidance_id": issuance.get("guidance_id"),
        "card_id": issuance.get("card_id"),
        "variant_id": issuance.get("variant_id"),
        "decision": target.get("decision") or issuance.get("decision"),
        "expires_at": issuance.get("expires_at"),
    }
    try:
        expires_at = _as_utc(issuance.get("expires_at"), name="expires_at")
    except Exception:
        return {
            **base,
            "available": False,
            "reason": "GUIDANCE_EXPIRED",
            "missed": True,
            "missed_reason": "INVALID_EXPIRY",
        }
    if now_dt >= expires_at:
        return {
            **base,
            "available": False,
            "reason": "GUIDANCE_EXPIRED",
            "missed": True,
            "missed_reason": "GUIDANCE_EXPIRED",
            "expires_at": expires_at.isoformat(),
        }
    observation = market_maker_observation(issuance, account_id=account_id)
    if observation is None:
        return {**base, "available": False, "reason": "NOT_OBSERVED_BY_ROLE", "missed": False}
    if guidance_remaining(issuance, account_id) <= 0:
        return {**base, "available": False, "reason": "ROUNDS_EXHAUSTED", "missed": False}
    observation_at = _mm_observation_at(observation)
    delay = mm_guidance_delay_seconds(
        str(issuance.get("issuance_id") or ""),
        account_id,
        variant_id=str(issuance.get("variant_id") or ""),
    )
    if observation_at is None:
        # No parseable delivery/broadcast timestamp: do not invent a future
        # delay; treat the gate as due now (old data compatibility).
        effective_at = now_dt
    else:
        effective_at = observation_at + timedelta(seconds=float(delay))
    entry = {
        **base,
        "observation": observation,
        "observation_kind": observation.get("kind"),
        "observation_at": observation_at.isoformat() if observation_at else None,
        "delay_seconds": float(delay),
        "effective_at": effective_at.isoformat(),
        "expires_at": expires_at.isoformat(),
    }
    if now_dt < effective_at:
        return {
            **entry,
            "available": False,
            "reason": "GUIDANCE_NOT_YET_DUE",
            "missed": False,
            "remaining_seconds": (effective_at - now_dt).total_seconds(),
        }
    return {
        **entry,
        "available": True,
        "reason": "AVAILABLE",
        "missed": False,
        "remaining_seconds": max(0.0, (expires_at - now_dt).total_seconds()),
    }


__all__ = [
    "BOT_DECISIONS",
    "BOT_ROLES",
    "DEFAULT_TTL_SECONDS",
    "GUIDANCE_ISSUED_EVENT",
    "GUIDANCE_KEY",
    "GuidanceTarget",
    "MM_DECISIONS",
    "ROLE_INSTITUTION",
    "ROLE_MM",
    "ROLE_RETAIL",
    "ROLE_TRADER",
    "active_guidance_for_variant",
    "bot_role_matches",
    "bot_target_matches",
    "consume_guidance",
    "delivery_observation",
    "describe_issuance",
    "ensure_guidance_schema",
    "guidance_remaining",
    "guidance_state",
    "list_guidance_issuances",
    "market_maker_observation",
    "mm_guidance_availability",
    "mm_guidance_delay_seconds",
    "mm_target_matches",
    "parse_system_guidance",
    "public_observation",
    "register_issued_guidance",
]
