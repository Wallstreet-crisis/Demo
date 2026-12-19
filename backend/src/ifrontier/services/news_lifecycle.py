"""Read-only lifecycle classification for news material and public facts.

Design 25 §3/§4 and design 26 §2/§3.  This module **never** deletes a news row,
cancels a contract/obligation, rolls back a trade or rewrites a world fact: it
only answers "is this material still prominent / still allowed to propagate /
still actionable, and what has ended?" for one observer at one room-clock
instant.  Every output is derived from records the observer may already read
(public broadcasts, own receipts/deliveries, public fact reports); an
unpublished/private material is reported as *unknown* (``None``) rather than
as "expired", so an expiry flag can never become an oracle for hidden state.

Four different deadlines are kept apart:

* ``flash`` -- the prominent position of a version, first try 90 s after the
  source root's first publication; a reader who already read it may collapse
  it early.
* ``natural`` -- natural re-propagation, first try 180 s after the source
  root's first publication.  Editing, resending or re-promoting never extends
  it; an already-paid delivery still completes and may be labelled old news.
* ``read_protection`` -- a short (15 s) display protection for a reader's
  first arrival of material that would otherwise vanish (e.g. a counter
  report received at second 89).  It never extends trading, inspection,
  authorization or system-guidance deadlines.
* ``action`` / ``business`` -- an action opportunity starts at
  ``max(actual delivery, effective_at) + reaction delay`` and may end at an
  explicit business/authorization deadline; world/account states (a bank
  still suspending redemption, a contract still due) are governed by their
  own business rules and are **not** ended because a news item aged out.
"""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from ifrontier.infra.sqlite import news as news_db
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services.game_time import economic_now, parse_time_utc

FLASH_WINDOW_ENV = "IF_NEWS_FLASH_WINDOW_SECONDS"
NATURAL_WINDOW_ENV = "IF_NEWS_NATURAL_WINDOW_SECONDS"
READ_PROTECTION_ENV = "IF_NEWS_READ_PROTECTION_SECONDS"
CHANGE_LOOKBACK_ENV = "IF_NEWS_CHANGE_LOOKBACK_SECONDS"

DEFAULT_FLASH_SECONDS = 90
DEFAULT_NATURAL_SECONDS = 180
DEFAULT_READ_PROTECTION_SECONDS = 15
DEFAULT_CHANGE_LOOKBACK_SECONDS = 180

_BROADCAST_EVENTS = ("news.broadcasted", "EventType.NEWS_BROADCASTED")


@dataclass(frozen=True)
class LifecycleConfig:
    """Experimental timing windows (room-game seconds, 1x speed)."""

    flash_seconds: int = DEFAULT_FLASH_SECONDS
    natural_seconds: int = DEFAULT_NATURAL_SECONDS
    read_protection_seconds: int = DEFAULT_READ_PROTECTION_SECONDS
    change_lookback_seconds: int = DEFAULT_CHANGE_LOOKBACK_SECONDS

    def flash_end(self, root_published_at: datetime) -> datetime:
        return root_published_at + timedelta(seconds=max(0, int(self.flash_seconds)))

    def natural_end(self, root_published_at: datetime) -> datetime:
        return root_published_at + timedelta(seconds=max(0, int(self.natural_seconds)))

    def protection_end(self, first_received_at: datetime) -> datetime:
        return first_received_at + timedelta(
            seconds=max(0, int(self.read_protection_seconds))
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "flash_seconds": int(self.flash_seconds),
            "natural_seconds": int(self.natural_seconds),
            "read_protection_seconds": int(self.read_protection_seconds),
            "change_lookback_seconds": int(self.change_lookback_seconds),
        }


def _env_seconds(name: str, default: int, *, minimum: int = 0, maximum: int = 86400) -> int:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return int(default)
    try:
        value = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        return int(default)
    return max(int(minimum), min(int(maximum), value))


def load_lifecycle_config() -> LifecycleConfig:
    """Read the configurable timing windows (environment overrides)."""
    return LifecycleConfig(
        flash_seconds=_env_seconds(FLASH_WINDOW_ENV, DEFAULT_FLASH_SECONDS, minimum=0, maximum=3600),
        natural_seconds=_env_seconds(NATURAL_WINDOW_ENV, DEFAULT_NATURAL_SECONDS, minimum=0, maximum=7200),
        read_protection_seconds=_env_seconds(
            READ_PROTECTION_ENV, DEFAULT_READ_PROTECTION_SECONDS, minimum=0, maximum=600
        ),
        change_lookback_seconds=_env_seconds(
            CHANGE_LOOKBACK_ENV, DEFAULT_CHANGE_LOOKBACK_SECONDS, minimum=0, maximum=7200
        ),
    )


# ---------------------------------------------------------------------------
# Small time helpers
# ---------------------------------------------------------------------------


def resolve_now(now: datetime | str | None = None) -> datetime:
    """Resolve the room economic clock (never a client-supplied wall time)."""
    if now is None:
        value = economic_now()
    else:
        value = parse_time_utc(now, name="now")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_optional(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        return parse_time_utc(value, name="timestamp")
    except (TypeError, ValueError):
        return None


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


def _seconds_between(now: datetime, when: datetime | None) -> float | None:
    if when is None:
        return None
    return round((when - now).total_seconds(), 3)


def _remaining(now: datetime, end: datetime | None) -> float:
    if end is None:
        return 0.0
    return round(max(0.0, (end - now).total_seconds()), 3)


# ---------------------------------------------------------------------------
# News lineage / publication anchors
# ---------------------------------------------------------------------------


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, Mapping):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _load_variant(variant_id: str) -> dict[str, Any] | None:
    row = news_db.get_variant(str(variant_id))
    return dict(row) if row is not None else None


def _load_card(card_id: str) -> dict[str, Any] | None:
    card = news_db.get_main_card(str(card_id))
    if card is None:
        return None
    return {
        "card_id": card.card_id,
        "kind": card.kind,
        "publisher_id": card.publisher_id,
        "published_at": card.published_at,
        "created_at": card.created_at,
        "scheduled_at": card.scheduled_at,
        "symbols": list(card.symbols or []),
        "tags": list(card.tags or []),
        "is_suppressed": bool(card.is_suppressed),
    }


def first_public_at(variant_id: str) -> datetime | None:
    """Earliest ``news.broadcasted`` event time for one exact version."""
    try:
        row = get_connection().execute(
            "SELECT occurred_at FROM events WHERE event_type IN (?, ?) "
            "AND json_extract(payload_json, '$.variant_id') = ? "
            "ORDER BY occurred_at ASC, rowid ASC LIMIT 1",
            (*_BROADCAST_EVENTS, str(variant_id)),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return _parse_optional(row["occurred_at"]) if row is not None else None


def lineage(variant_id: str, *, resolve_public: bool = True) -> dict[str, Any] | None:
    """Resolve the parent chain and source-root material date for a version.

    The *raw material date* is the source root's publication time (falling back
    to the root's ``created_at``).  A rewritten version never resets it, and a
    re-promoted old report keeps its original date.  ``source_group`` is the
    card id -- the same grouping readers use for "same source" comparisons.
    """
    variant = _load_variant(variant_id)
    if variant is None:
        return None
    chain: list[dict[str, Any]] = [variant]
    seen = {str(variant_id)}
    cursor = variant
    for _ in range(64):
        parent_id = str(cursor.get("parent_variant_id") or "").strip()
        if not parent_id or parent_id in seen:
            break
        parent = _load_variant(parent_id)
        if parent is None:
            break
        seen.add(parent_id)
        chain.append(parent)
        cursor = parent
    root = chain[-1]
    card_id = str(root.get("card_id") or variant.get("card_id") or "")
    raw_date = _parse_optional(root.get("published_at")) or _parse_optional(
        root.get("created_at")
    )
    source_public = (
        first_public_at(str(root.get("variant_id")))
        if resolve_public and root.get("variant_id")
        else None
    )
    return {
        "variant_id": str(variant_id),
        "card_id": card_id,
        "source_group": card_id,
        "root_variant_id": str(root.get("variant_id") or ""),
        "parent_variant_id": variant.get("parent_variant_id"),
        "depth": max(0, len(chain) - 1),
        "mutation_depth": int(variant.get("mutation_depth") or 0),
        "root": root,
        "chain": chain,
        "raw_date": raw_date,
        "root_first_public_at": source_public,
        "version_published_at": _parse_optional(variant.get("published_at"))
        or _parse_optional(variant.get("created_at")),
        "author_id": str(variant.get("author_id") or ""),
        "is_derived": bool(variant.get("parent_variant_id")),
    }


def source_window(variant_id: str, *, config: LifecycleConfig | None = None) -> dict[str, Any] | None:
    """Natural/flash anchors for a version, bound to the source root material."""
    cfg = config or load_lifecycle_config()
    info = lineage(variant_id)
    if info is None:
        return None
    anchor = info["raw_date"] or info["root_first_public_at"]
    if anchor is None:
        return {
            "variant_id": str(variant_id),
            "card_id": info["card_id"],
            "source_group": info["source_group"],
            "root_variant_id": info["root_variant_id"],
            "raw_date": None,
            "anchor": None,
            "flash_end": None,
            "natural_end": None,
        }
    return {
        "variant_id": str(variant_id),
        "card_id": info["card_id"],
        "source_group": info["source_group"],
        "root_variant_id": info["root_variant_id"],
        "raw_date": anchor,
        "anchor": anchor,
        "flash_end": cfg.flash_end(anchor),
        "natural_end": cfg.natural_end(anchor),
    }


def is_natural_forward_allowed(
    variant_id: str,
    *,
    now: datetime | str | None = None,
    config: LifecycleConfig | None = None,
) -> bool:
    """Whether the source root's natural propagation window is still open.

    Re-promotion, edits, ownership transfer, restart or re-delivery never
    extend this window.  Paid promotion batches bought earlier are separate
    commitments and are not cancelled by this check.
    """
    cfg = config or load_lifecycle_config()
    now_dt = resolve_now(now)
    window = source_window(variant_id, config=cfg)
    if window is None or window["natural_end"] is None:
        return False
    return now_dt < window["natural_end"]


# ---------------------------------------------------------------------------
# Observer knowledge / first-receipt resolution
# ---------------------------------------------------------------------------


def _observer_readable(observer: str, variant_id: str, now: datetime) -> bool:
    try:
        from ifrontier.services.news_delivery import observer_can_read_variant

        return bool(observer_can_read_variant(observer, str(variant_id), as_of=now))
    except Exception:
        return False


def _first_delivery_time(observer: str, variant_id: str) -> tuple[datetime | None, str | None]:
    """Earliest actual delivery/receipt of one version to one observer.

    Prefers the unified room-clock receipt, then the legacy delivery row (whose
    timestamp the service now writes from the room clock), then a matching
    ``news.delivered`` event for rows written by older code paths.  The source
    of the timestamp is returned so callers can be honest about legacy rows.
    """
    candidates: list[tuple[datetime, str]] = []
    conn = get_connection()
    try:
        # Index (user_id, delivered_at) lets the earliest matching row be found
        # without reading every receipt this observer ever had; a repost storm
        # of one version therefore costs O(1) rows here.
        rows = conn.execute(
            "SELECT delivered_at FROM news_delivery_receipts "
            "WHERE user_id = ? AND variant_id = ? "
            "ORDER BY delivered_at ASC LIMIT 2",
            (str(observer), str(variant_id)),
        ).fetchall()
        for row in rows:
            ts = _parse_optional(row["delivered_at"])
            if ts is not None:
                candidates.append((ts, "receipt"))
    except sqlite3.OperationalError:
        pass
    try:
        rows = conn.execute(
            "SELECT delivery_id, delivered_at FROM news_deliveries "
            "WHERE to_player_id = ? AND variant_id = ? "
            "ORDER BY delivered_at ASC LIMIT 2",
            (str(observer), str(variant_id)),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    if rows:
        # Resolve room-clock event times in one bounded lookup for old rows.
        delivery_ids = [str(r["delivery_id"]) for r in rows if r["delivery_id"]]
        event_times: dict[str, datetime] = {}
        if delivery_ids:
            marks = ",".join("?" for _ in delivery_ids)
            try:
                ev_rows = conn.execute(
                    "SELECT occurred_at, json_extract(payload_json, '$.delivery_id') AS did "
                    "FROM events WHERE event_type IN ('news.delivered', 'EventType.NEWS_DELIVERED') "
                    f"AND json_extract(payload_json, '$.delivery_id') IN ({marks})",
                    tuple(delivery_ids),
                ).fetchall()
                for ev in ev_rows:
                    ts = _parse_optional(ev["occurred_at"])
                    if ts is not None and ev["did"]:
                        event_times[str(ev["did"])] = ts
            except sqlite3.OperationalError:
                event_times = {}
        for row in rows:
            event_ts = event_times.get(str(row["delivery_id"]))
            if event_ts is not None:
                candidates.append((event_ts, "delivery_event"))
            else:
                ts = _parse_optional(row["delivered_at"])
                if ts is not None:
                    candidates.append((ts, "delivery_row"))
    if not candidates:
        return None, None
    candidates.sort(key=lambda item: item[0])
    return candidates[0]


def observer_knowledge(
    observer: str | None,
    variant_id: str,
    *,
    now: datetime | str | None = None,
    public_at: datetime | None = None,
) -> dict[str, Any]:
    """How/when one observer could first know an exact version.

    * own receipt / legacy delivery -> that time;
    * public broadcast -> broadcast time (legally visible to everyone);
    * author / publisher / owner -> version publication time;
    * otherwise unknown (``known_at=None``); never inferred from hidden state.
    """
    now_dt = resolve_now(now)
    public_ts = public_at if public_at is not None else first_public_at(variant_id)
    if public_ts is not None and public_ts > now_dt:
        public_ts = None
    info = lineage(variant_id)
    received_ts, time_source = (None, None)
    if observer:
        received_ts, time_source = _first_delivery_time(observer, variant_id)
        if received_ts is not None and received_ts > now_dt:
            received_ts = None
    candidates: list[tuple[datetime, str]] = []
    if received_ts is not None:
        candidates.append((received_ts, time_source or "delivery"))
    if public_ts is not None:
        candidates.append((public_ts, "broadcast"))
    if observer and info is not None:
        own = False
        if str(info.get("author_id") or "") == str(observer):
            own = True
        else:
            try:
                card = news_db.get_news(card_id=info["card_id"], variant_id=None)
                if card is not None and str(card.publisher_id or "") == str(observer):
                    own = True
                owner = news_db.get_card_owner(info["card_id"])
                if owner is not None and str(owner) == str(observer):
                    own = True
            except Exception:
                own = False
        if own and info.get("version_published_at") is not None:
            own_ts = info["version_published_at"]
            if own_ts <= now_dt:
                candidates.append((own_ts, "author_or_owner"))
    if not candidates:
        return {
            "known_at": None,
            "first_received_at": received_ts,
            "public_at": public_ts,
            "time_source": time_source,
            "received": False,
            "legally_visible": False,
        }
    candidates.sort(key=lambda item: item[0])
    known_at, source = candidates[0]
    return {
        "known_at": known_at,
        "first_received_at": received_ts,
        "public_at": public_ts,
        "time_source": source,
        "received": received_ts is not None,
        "legally_visible": True,
    }


def visible_lineage(
    variant_id: str,
    *,
    observer: str | None,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Ancestry the observer may actually see (no unseen version ids leak).

    Walks the parent chain from the version upward and stops at the first
    ancestor the observer could not know at the cutoff (own receipt/delivery,
    public broadcast, or authorship).  ``parent_variant_id`` /
    ``root_variant_id`` are therefore ``None`` when the corresponding earlier
    version was never received; a root id is only exposed when the whole chain
    up to the root is visible.  For the root version itself, ``root_variant_id``
    is its own id (not a leak).
    """
    cutoff = resolve_now(now)
    info = lineage(variant_id)
    if info is None:
        return {
            "parent_variant_id": None,
            "root_variant_id": None,
            "visible_root_variant_id": None,
            "visible_chain": [],
            "is_derived": False,
            "is_root": False,
        }
    chain = info["chain"]
    root_id = str(info["root_variant_id"] or "")
    if len(chain) <= 1:
        return {
            "parent_variant_id": None,
            "root_variant_id": root_id or None,
            "visible_root_variant_id": root_id or None,
            "visible_chain": [],
            "is_derived": False,
            "is_root": True,
        }
    if not observer:
        return {
            "parent_variant_id": None,
            "root_variant_id": None,
            "visible_root_variant_id": None,
            "visible_chain": [],
            "is_derived": False,
            "is_root": False,
        }
    visible_chain: list[str] = []
    for ancestor in chain[1:]:
        ancestor_id = str(ancestor.get("variant_id") or "")
        if not ancestor_id:
            break
        known = observer_knowledge(observer, ancestor_id, now=cutoff)
        if known.get("known_at") is None:
            break
        visible_chain.append(ancestor_id)
    parent_visible = visible_chain[0] if visible_chain else None
    reached_root = bool(root_id and visible_chain and visible_chain[-1] == root_id)
    return {
        "parent_variant_id": parent_visible,
        "root_variant_id": root_id if reached_root else None,
        "visible_root_variant_id": root_id if reached_root else None,
        "visible_chain": visible_chain,
        "is_derived": bool(parent_visible),
        "is_root": False,
    }


# ---------------------------------------------------------------------------
# Action / business deadlines (kept independent from news windows)
# ---------------------------------------------------------------------------


def action_schedule(
    *,
    now: datetime | str | None = None,
    delivered_at: datetime | str | None = None,
    effective_at: datetime | str | None = None,
    reaction_delay_seconds: int = 0,
    action_deadline: datetime | str | None = None,
) -> dict[str, Any]:
    """Action eligibility for one reader, separate from news prominence.

    ``available_at = max(actual delivery, effective_at) + reaction delay``.
    ``action_deadline`` is an explicit authorization/guidance/business cutoff
    (never derived from the flash or natural window).  A human with no explicit
    deadline may still trade after the news is archived.
    """
    now_dt = resolve_now(now)
    delivered_dt = _parse_optional(delivered_at)
    effective_dt = _parse_optional(effective_at)
    deadline_dt = _parse_optional(action_deadline)
    if delivered_dt is None:
        return {
            "available_at": None,
            "deadline": _iso(deadline_dt),
            "status": "NOT_RECEIVED",
            "available": False,
            "missed_reason": "not_received",
            "remaining_seconds": 0.0,
        }
    base = max(delivered_dt, effective_dt) if effective_dt is not None else delivered_dt
    delay = max(0, int(reaction_delay_seconds or 0))
    available_at = base + timedelta(seconds=delay)
    if deadline_dt is not None and available_at > deadline_dt:
        return {
            "available_at": _iso(available_at),
            "deadline": _iso(deadline_dt),
            "status": "MISSED",
            "available": False,
            "missed_reason": "deadline_before_available",
            "remaining_seconds": 0.0,
        }
    if now_dt < available_at:
        return {
            "available_at": _iso(available_at),
            "deadline": _iso(deadline_dt),
            "status": "WAITING",
            "available": False,
            "missed_reason": None,
            "remaining_seconds": _remaining(now_dt, available_at),
        }
    if deadline_dt is not None and now_dt > deadline_dt:
        return {
            "available_at": _iso(available_at),
            "deadline": _iso(deadline_dt),
            "status": "EXPIRED",
            "available": False,
            "missed_reason": "action_deadline_passed",
            "remaining_seconds": 0.0,
        }
    return {
        "available_at": _iso(available_at),
        "deadline": _iso(deadline_dt),
        "status": "AVAILABLE",
        "available": True,
        "missed_reason": None,
        "remaining_seconds": _remaining(now_dt, deadline_dt) if deadline_dt else None,
    }


def business_schedule(
    *,
    now: datetime | str | None = None,
    business_deadline: datetime | str | None = None,
    business_state: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Business/account state deadlines, independent of news expiry."""
    now_dt = resolve_now(now)
    deadline_dt = _parse_optional(business_deadline)
    status = "NONE"
    if business_state in {"active", "open", "suspended", "valid", "ended", "retracted"}:
        # Caller supplied an authoritative business state (e.g. still suspended,
        # contract still due); news ageing never overrides it.
        status = str(business_state)
    if deadline_dt is not None:
        if now_dt > deadline_dt:
            status = "EXPIRED" if status in {"NONE", "FUTURE", "OPEN", "DUE"} else status
        elif now_dt == deadline_dt:
            status = "DUE" if status in {"NONE", "FUTURE", "OPEN"} else status
        elif status in {"NONE", "FUTURE"}:
            status = "OPEN"
    return {
        "deadline": _iso(deadline_dt),
        "status": status,
        "remaining_seconds": _remaining(now_dt, deadline_dt) if deadline_dt else None,
        "independent_of_news": True,
        "note": note,
    }


# ---------------------------------------------------------------------------
# Variant lifecycle
# ---------------------------------------------------------------------------


def _is_important_material(
    variant: Mapping[str, Any],
    *,
    explicit: bool | None,
    issue: Mapping[str, Any] | None,
) -> tuple[bool, str]:
    if explicit is True:
        return True, "explicit_important"
    if explicit is False:
        return False, "explicit_not_important"
    if variant.get("parent_variant_id"):
        return True, "derived_or_corrected_version"
    if issue:
        if issue.get("corrects_variant_id") or issue.get("supersedes_variant_id"):
            return True, "formal_correction"
    return False, "ordinary"


def evaluate_variant_lifecycle(
    variant_id: str,
    *,
    now: datetime | str | None = None,
    observer: str | None = None,
    reaction_delay_seconds: int = 0,
    action_deadline: datetime | str | None = None,
    business_deadline: datetime | str | None = None,
    business_state: str | None = None,
    important: bool | None = None,
    read_at: datetime | str | None = None,
    delivered_at: datetime | str | None = None,
    effective_at: datetime | str | None = None,
    first_received_at: datetime | str | None = None,
    public_at: datetime | str | None = None,
    assume_visible: bool = False,
    config: LifecycleConfig | None = None,
) -> dict[str, Any] | None:
    """Read-only lifecycle for one version and one observer (or public only).

    Returns ``None`` when the observer cannot lawfully read the version, when
    the version does not exist, or (for public mode) when it was never publicly
    broadcast.  ``None`` is deliberately indistinguishable from "no such
    material": an expiry label must not reveal unpublished/private state.
    """
    cfg = config or load_lifecycle_config()
    now_dt = resolve_now(now)
    if assume_visible and observer is not None:
        # Internal fast path: the caller already selected this version from the
        # observer's own receipts/deliveries/broadcast scope, so no extra
        # permission/knowledge lookups are needed (and none of them are exposed).
        public_ts = _parse_optional(public_at)
    else:
        public_ts = first_public_at(variant_id)
    if public_ts is not None and public_ts > now_dt:
        public_ts = None

    if observer is None:
        # Public mode: only published material; nothing private can leak.
        if public_ts is None:
            return None
    elif not assume_visible:
        if not _observer_readable(str(observer), str(variant_id), now_dt):
            # Public material broadcast at/before now is readable even without a
            # personal delivery row; anything else is withheld.
            if public_ts is None:
                return None

    info = lineage(variant_id)
    if info is None:
        return None
    variant = info["chain"][0]
    if assume_visible and observer is not None:
        known_override = _parse_optional(delivered_at)
        received_override = _parse_optional(first_received_at)
        knowledge = {
            "known_at": known_override,
            "first_received_at": received_override,
            "public_at": public_ts,
            "time_source": "caller",
            "received": received_override is not None,
            "legally_visible": known_override is not None,
        }
    else:
        knowledge = observer_knowledge(
            observer, variant_id, now=now_dt, public_at=public_ts
        )
    if observer is not None and not knowledge["legally_visible"]:
        return None

    explicit_delivered = _parse_optional(delivered_at)
    explicit_effective = _parse_optional(effective_at)
    first_received = knowledge["first_received_at"]
    first_known = knowledge["known_at"] if observer is not None else public_ts
    if explicit_delivered is not None and not (assume_visible and observer is not None):
        first_received = explicit_delivered
        if first_known is None or explicit_delivered < first_known:
            first_known = explicit_delivered
    if first_known is not None and first_known > now_dt:
        first_known = None

    anchor = info["raw_date"] or info["root_first_public_at"]
    flash_end = cfg.flash_end(anchor) if anchor is not None else None
    natural_end = cfg.natural_end(anchor) if anchor is not None else None

    read_dt = _parse_optional(read_at)
    # A delivery row may already carry a read marker (no product writer sets it
    # yet; callers/tests may pass read_at explicitly).  Reading early collapses
    # the prominent position only -- it never shortens protection/deadlines.
    if read_dt is None and observer is not None:
        try:
            row = get_connection().execute(
                "SELECT MAX(is_read) AS read_flag FROM news_deliveries "
                "WHERE to_player_id = ? AND variant_id = ?",
                (str(observer), str(variant_id)),
            ).fetchone()
            if row is not None and int(row["read_flag"] or 0) > 0:
                read_dt = first_known or now_dt
        except sqlite3.OperationalError:
            read_dt = None

    # The prominent position is anchored to the source root's first
    # publication (raw date); a late delivery is old news, not a new flash.
    flash_started = anchor
    flash_collapsed = bool(read_dt is not None and read_dt <= now_dt)
    flash_active = bool(
        flash_end is not None
        and now_dt < flash_end
        and not flash_collapsed
        and (first_known is None or first_known <= now_dt)
    )
    if flash_active:
        flash_reason = "active"
    elif flash_collapsed:
        flash_reason = "collapsed_by_read"
    elif flash_end is None:
        flash_reason = "unknown_anchor"
    else:
        flash_reason = "window_closed"

    natural_active = bool(natural_end is not None and now_dt < natural_end)
    natural_reason = "active" if natural_active else ("unknown_anchor" if natural_end is None else "window_closed")

    # Reading protection: a first arrival that is important (derived/correction,
    # explicit) or that lands inside the natural window before the flash can
    # vanish.  It protects the display only.
    issue = None
    try:
        from ifrontier.infra.sqlite import news_issuance as issuance_db

        issue = issuance_db.get_issuance(str(variant_id))
    except Exception:
        issue = None
    important_flag, importance_reason = _is_important_material(
        variant, explicit=important, issue=issue
    )
    protection_start = first_known
    protection_end = (
        cfg.protection_end(protection_start) if protection_start is not None else None
    )
    protection_eligible = False
    protection_reason = "no_first_arrival"
    if protection_start is not None and protection_start <= now_dt:
        if protection_start < (natural_end or now_dt + timedelta(seconds=1)):
            protection_eligible = True
            protection_reason = "first_arrival_within_window"
        elif important_flag:
            protection_eligible = True
            protection_reason = f"late_important_{importance_reason}"
        else:
            protection_reason = "first_arrival_after_window"
    protection_active = bool(
        protection_eligible and protection_end is not None and now_dt < protection_end
    )

    old_news = bool(
        first_known is not None
        and natural_end is not None
        and first_known >= natural_end
    )
    is_old = bool(natural_end is not None and now_dt >= natural_end)
    archived = not flash_active and not protection_active and not natural_active

    # Action eligibility uses the first legal visibility (public broadcast
    # included); effective_at may be supplied by the delivery receipt.
    effective_dt = explicit_effective or first_known
    action = action_schedule(
        now=now_dt,
        delivered_at=first_known,
        effective_at=effective_dt,
        reaction_delay_seconds=reaction_delay_seconds,
        action_deadline=action_deadline,
    )
    business = business_schedule(
        now=now_dt,
        business_deadline=business_deadline,
        business_state=business_state,
        note="world/account state follows its own rules; news expiry does not end it",
    )

    missed_reasons: list[str] = []
    if first_known is None:
        missed_reasons.append("not_visible")
    elif first_known > now_dt:
        missed_reasons.append("not_yet_visible")
    if old_news:
        missed_reasons.append("arrived_after_natural_window")
    if action["status"] == "MISSED":
        missed_reasons.append(str(action["missed_reason"] or "action_missed"))
    if action["status"] == "EXPIRED":
        missed_reasons.append("action_deadline_passed")

    return {
        "variant_id": str(variant_id),
        "card_id": info["card_id"],
        "source_group": info["source_group"],
        "root_variant_id": info["root_variant_id"],
        "parent_variant_id": variant.get("parent_variant_id"),
        "observer": observer,
        "now": _iso(now_dt),
        "raw_date": _iso(anchor),
        "version_published_at": _iso(info["version_published_at"]),
        "root_first_public_at": _iso(info["root_first_public_at"]),
        "first_public_at": _iso(public_ts),
        "first_received_at": _iso(first_received),
        "first_known_at": _iso(first_known),
        "time_source": knowledge["time_source"],
        "effective_at": _iso(effective_dt),
        "is_derived": bool(info["is_derived"]),
        "is_correction": bool(
            variant.get("parent_variant_id")
            or (issue and (issue.get("corrects_variant_id") or issue.get("supersedes_variant_id")))
        ),
        "flash": {
            "active": flash_active,
            "started_at": _iso(flash_started),
            "ends_at": _iso(flash_end),
            "remaining_seconds": _remaining(now_dt, flash_end) if flash_active else 0.0,
            "collapsed_by_read": flash_collapsed,
            "read_at": _iso(read_dt),
            "reason": flash_reason,
        },
        "natural": {
            "active": natural_active,
            "started_at": _iso(anchor),
            "window_end": _iso(natural_end),
            "remaining_seconds": _remaining(now_dt, natural_end) if natural_active else 0.0,
            "reason": natural_reason,
        },
        "read_protection": {
            "active": protection_active,
            "eligible": protection_eligible,
            "started_at": _iso(protection_start),
            "ends_at": _iso(protection_end),
            "remaining_seconds": _remaining(now_dt, protection_end) if protection_active else 0.0,
            "important": important_flag,
            "importance_reason": importance_reason,
            "reason": protection_reason,
            "display_only": True,
        },
        "action": action,
        "business": business,
        "archived": archived,
        "is_old": is_old,
        "old_news": old_news,
        "missed_reasons": missed_reasons,
        "retained": True,
        "deleted": False,
        "config": cfg.as_dict(),
    }




__all__ = [
    "LifecycleConfig",
    "load_lifecycle_config",
    "resolve_now",
    "lineage",
    "first_public_at",
    "source_window",
    "is_natural_forward_allowed",
    "observer_knowledge",
    "action_schedule",
    "business_schedule",
    "evaluate_variant_lifecycle",
    "classify_public_facts",
    "evaluate_fact_lifecycle",
]


def __getattr__(name: str):
    # Sibling modules keep the files under the review line budget; the names
    # stay importable through this facade.
    if name in {"classify_public_facts", "evaluate_fact_lifecycle"}:
        from ifrontier.services import news_fact_lifecycle

        return getattr(news_fact_lifecycle, name)
    if name in {"handle_lifecycle_task", "TIME_TASK_HANDLERS"}:
        try:
            from ifrontier.services import news_lifecycle_tasks
        except Exception:  # pragma: no cover - partial checkout must stay importable
            raise AttributeError(name) from None

        return getattr(news_lifecycle_tasks, name)
    raise AttributeError(name)
