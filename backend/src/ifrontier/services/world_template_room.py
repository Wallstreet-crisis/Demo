"""Runtime room snapshots for world templates.

The room database owns one immutable snapshot (``room_world_template_snapshot``)
and the prewritten text candidates (``world_card_variants``).  Prewritten
candidates are never written to ``news``: runtime predicates such as
``has_variant`` / ``list_pending_scenario_cards`` therefore only observe
performed runtime versions.

Lifecycle
---------
``initialize_room_world_template`` runs from ``RoomEngine.initialize_db``:

1. an existing snapshot is applied idempotently (missing cards are inserted;
   already-running rows are never overwritten);
2. a legacy room that already contains scenario cards adopts those rows as its
   snapshot (preserving the version it was running, not the mutable global
   authoring copy);
3. otherwise the scenario referenced by room meta is captured exactly once,
   with the room's opening logical clock as the time base.

Explicit ``prepare_room_world_template`` / ``reload_room_world_template`` is
the only path that replaces a snapshot or refreshes unperformed cards.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

from ifrontier.app.room_meta import load_room_meta, room_exists
from ifrontier.infra.sqlite.db import get_connection, room_id_var
from ifrontier.infra.sqlite.world_template import (
    immediate_transaction,
    init_world_template_room_schema,
    insert_news_row,
    json_dumps,
    json_obj,
    table_exists,
    utc_now_iso,
)
from ifrontier.services import game_time
from ifrontier.services import world_template as world_template_store
from ifrontier.services.world_template_common import (
    WorldPackageError,
    materialize_world_package,
    package_content_hash,
    parse_iso_utc,
)
from ifrontier.services.world_template_package import normalize_world_package

_log = logging.getLogger(__name__)

_BROADCAST_EVENTS = ("news.broadcasted", "EventType.NEWS_BROADCASTED")
_DELIVERED_EVENTS = ("news.delivered", "EventType.NEWS_DELIVERED")
_EMITTED_EVENTS = ("news.variant_emitted", "EventType.NEWS_VARIANT_EMITTED")
_SETTLED_EVENTS = ("news.scenario.settled", "EventType.NEWS_SCENARIO_SETTLED")


@contextmanager
def _room_scope(room_id: str) -> Iterator[None]:
    token = room_id_var.set(str(room_id))
    try:
        yield
    finally:
        room_id_var.reset(token)


def _room_conn(room_id: str, *, ensure_schema: bool = True) -> sqlite3.Connection:
    conn = get_connection()
    if getattr(conn, "row_factory", None) is None:
        conn.row_factory = sqlite3.Row
    if ensure_schema:
        init_world_template_room_schema(conn)
    return conn


def _room_available(room_id: str) -> bool:
    try:
        return bool(room_exists(room_id))
    except Exception:
        return False


def _fallback_package_hash(package: Dict[str, Any]) -> str:
    semantic = {
        "metadata": package.get("metadata") or {},
        "extensions": package.get("extensions") or {},
        "background_story": package.get("background_story") or "",
        "worldview": package.get("worldview") or {},
        "news_store_items": package.get("news_store_items") or [],
        "cards": package.get("cards") or [],
    }
    blob = json.dumps(semantic, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _normalize_time_base(room_id: str, time_base: Any) -> Dict[str, Any]:
    if time_base is None:
        return build_time_base(room_id)
    if isinstance(time_base, dict):
        raw = time_base.get("logical_start_utc") or time_base.get("start_utc") or time_base.get("at")
        if raw is None:
            raise ValueError("time_base needs logical_start_utc")
        start = parse_iso_utc(raw, name="time_base.logical_start_utc")
        out = dict(time_base)
        out["logical_start_utc"] = start.isoformat()
        out.setdefault("source", "explicit")
        return out
    start = parse_iso_utc(time_base, name="time_base")
    return {"logical_start_utc": start.isoformat(), "source": "explicit"}


def build_time_base(room_id: str) -> Dict[str, Any]:
    """Capture the room's opening time base once.

    Relative card offsets are resolved against ``logical_start_utc`` and then
    persisted in the snapshot; restarts never recompute them from the current
    clock, so pause/speed/restart cannot drift or accumulate cards.
    """

    with _room_scope(room_id):
        state = game_time.room_clock_state(room_id=room_id)
        meta = load_room_meta(room_id)
        gs = meta.game_settings if meta is not None else None
        return {
            "logical_start_utc": str(state["logical_now_utc"]),
            "captured_real_now_utc": str(state["real_now_utc"]),
            "game_started_at": (meta.game_started_at if meta is not None else None),
            "game_epoch_utc": (gs.game_epoch_utc if gs is not None else None),
            "game_time_enabled": bool(state.get("game_time_enabled")),
            "seconds_per_game_day": (gs.seconds_per_game_day if gs is not None else None),
            "time_speed_multiplier": float(state.get("time_speed_multiplier") or 1.0),
            "paused": bool(state.get("paused")),
            "source": "room_clock_at_snapshot",
        }


# ---------------------------------------------------------------------------
# Snapshot construction
# ---------------------------------------------------------------------------


def _build_snapshot_from_package(
    room_id: str,
    package: Dict[str, Any],
    *,
    scope_id: str,
    time_base: Dict[str, Any],
    source_scenario_id: Optional[str],
    card_instance_map: Optional[Dict[str, str]] = None,
    variant_instance_map: Optional[Dict[str, str]] = None,
    validate: bool = True,
    strict_normalize: bool = False,
) -> Dict[str, Any]:
    normalized: Optional[Dict[str, Any]]
    try:
        normalized = normalize_world_package(package)
        package_hash = package_content_hash(normalized)
        materialize_input = normalized
    except WorldPackageError as exc:
        if validate or strict_normalize:
            raise
        _log.warning(
            "room %s: legacy scenario snapshot uses unnormalized package: %s",
            room_id,
            exc.errors[:3] if getattr(exc, "errors", None) else exc,
        )
        normalized = None
        package_hash = _fallback_package_hash(package)
        materialize_input = package
    mat = materialize_world_package(
        materialize_input,
        scope_id=scope_id,
        time_base=time_base,
        resolve_time=True,
        card_instance_map=card_instance_map,
        variant_instance_map=variant_instance_map,
    )
    template = dict((normalized or package).get("template") or {})
    template_id = template.get("template_id") or source_scenario_id or f"room:{room_id}"
    now = utc_now_iso()
    return {
        "snapshot_version": 1,
        "room_id": str(room_id),
        "scope_id": str(scope_id),
        "template": template,
        "template_id": template_id,
        "template_version": template.get("version"),
        "source_scenario_id": source_scenario_id,
        "package_hash": package_hash,
        "time_base": dict(time_base),
        "created_at": now,
        "updated_at": now,
        "background_story": (normalized or package).get("background_story") or "",
        "worldview": (normalized or package).get("worldview") or {},
        "store_items": mat["store_items"],
        "cards": mat["cards"],
        "metadata": mat.get("metadata") or {},
        "extensions": mat.get("extensions") or {},
    }


def _capture_from_scenario(
    room_id: str,
    scenario_id: str,
    time_base: Dict[str, Any],
) -> Dict[str, Any]:
    inputs = world_template_store.get_scenario_materialization_inputs(scenario_id)
    return _build_snapshot_from_package(
        room_id,
        inputs["package"],
        scope_id=scenario_id,
        time_base=time_base,
        source_scenario_id=scenario_id,
        card_instance_map=inputs["card_instance_map"],
        variant_instance_map=inputs["variant_instance_map"],
        validate=False,
    )


def _capture_from_template(
    room_id: str,
    template_id: str,
    template_version: Optional[int],
    time_base: Dict[str, Any],
) -> Dict[str, Any]:
    package = world_template_store.export_template_package(
        template_id,
        version=template_version,
        scope="published",
    )
    return _build_snapshot_from_package(
        room_id,
        package,
        scope_id=room_id,
        time_base=time_base,
        source_scenario_id=None,
        validate=True,
        strict_normalize=True,
    )


def _capture_from_package(
    room_id: str, package: Any, time_base: Dict[str, Any]
) -> Dict[str, Any]:
    return _build_snapshot_from_package(
        room_id,
        package,
        scope_id=room_id,
        time_base=time_base,
        source_scenario_id=None,
        validate=True,
        strict_normalize=True,
    )


def _capture_from_existing_room(
    room_id: str, scenario_id: Optional[str], time_base: Dict[str, Any]
) -> Dict[str, Any]:
    """Adopt the cards a legacy room is already running as its snapshot."""

    with _room_scope(room_id):
        conn = _room_conn(room_id)
        if scenario_id:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM news WHERE scenario_id = ? AND variant_id IS NULL ORDER BY rowid ASC",
                    (scenario_id,),
                ).fetchall()
            ]
        else:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM news WHERE variant_id IS NULL ORDER BY rowid ASC"
                ).fetchall()
            ]
    now = utc_now_iso()
    cards: List[Dict[str, Any]] = []
    for row in rows:
        scheduled_at = row.get("scheduled_at")
        schedule: Optional[Dict[str, Any]] = None
        preview = None
        if scheduled_at:
            try:
                at = parse_iso_utc(scheduled_at).isoformat()
            except ValueError:
                at = str(scheduled_at)
            schedule = {"mode": "absolute", "at": at}
            preview = at
        cards.append(
            {
                "local_id": row["card_id"],
                "card_id": row["card_id"],
                "parent_local_id": row.get("parent_card_id"),
                "parent_card_id": row.get("parent_card_id"),
                "kind": row.get("kind") or "RUMOR",
                "text": row.get("text"),
                "symbols": json_obj(row.get("symbols_json"), []),
                "tags": json_obj(row.get("tags_json"), []),
                "truth_payload": json_obj(row.get("truth_payload_json"), {}),
                "image_uri": row.get("image_uri"),
                "image_anchor_id": row.get("image_anchor_id"),
                "preset_id": row.get("preset_id"),
                "publisher_id": row.get("publisher_id") or "system",
                "author_id": row.get("author_id"),
                "rarity": row.get("rarity") or "COMMON",
                "faction": row.get("faction"),
                "activation_prob": float(row.get("activation_prob") if row.get("activation_prob") is not None else 1.0),
                "schedule": schedule,
                "scheduled_at": preview,
                "preview_scheduled_at": preview,
                "success_criteria": json_obj(row.get("success_criteria_json"), {}),
                "failure_outcome": json_obj(row.get("failure_outcome_json"), {}),
                "metadata": {},
                "extensions": {},
                "variants": [],
            }
        )

    # Store / narrative config: room-level override if present, otherwise a
    # one-time read of the authoring copy for migration compatibility.
    store_items: List[Dict[str, Any]] = []
    background_story = ""
    worldview: Dict[str, Any] = {}
    meta = load_room_meta(room_id)
    if meta is not None and meta.game_settings.news_store_items:
        store_items = [item.model_dump() for item in meta.game_settings.news_store_items]
    if scenario_id:
        try:
            scenario_meta = world_template_store.get_scenario_meta(scenario_id)
        except Exception:
            scenario_meta = None
        if scenario_meta:
            background_story = scenario_meta.get("background_story") or ""
            worldview = scenario_meta.get("worldview") or {}
            if not store_items:
                store_items = scenario_meta.get("news_store_items") or []

    package_for_hash = {
        "background_story": background_story,
        "worldview": worldview,
        "news_store_items": store_items,
        "cards": cards,
        "metadata": {},
        "extensions": {},
    }
    return {
        "snapshot_version": 1,
        "room_id": str(room_id),
        "scope_id": scenario_id or room_id,
        "template": {
            "template_id": scenario_id or f"room:{room_id}",
            "version": None,
            "name": (background_story.split("\n")[0].strip()[:60] if background_story else (scenario_id or room_id)),
            "description": "",
        },
        "template_id": scenario_id or f"room:{room_id}",
        "template_version": None,
        "source_scenario_id": scenario_id,
        "package_hash": _fallback_package_hash(package_for_hash),
        "time_base": dict(time_base),
        "created_at": now,
        "updated_at": now,
        "background_story": background_story,
        "worldview": worldview,
        "store_items": store_items,
        "cards": cards,
        "metadata": {},
        "extensions": {},
    }


# ---------------------------------------------------------------------------
# Snapshot persistence and application
# ---------------------------------------------------------------------------


def _save_snapshot_row(
    conn: sqlite3.Connection,
    snapshot: Dict[str, Any],
    *,
    existing_created_at: Optional[str] = None,
) -> None:
    now = utc_now_iso()
    created_at = existing_created_at or snapshot.get("created_at") or now
    snapshot["created_at"] = created_at
    snapshot["updated_at"] = now
    conn.execute(
        """
        INSERT INTO room_world_template_snapshot (
            room_id, snapshot_version, template_id, template_version,
            source_scenario_id, package_hash, time_base_json, snapshot_json,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(room_id) DO UPDATE SET
            snapshot_version = excluded.snapshot_version,
            template_id = excluded.template_id,
            template_version = excluded.template_version,
            source_scenario_id = excluded.source_scenario_id,
            package_hash = excluded.package_hash,
            time_base_json = excluded.time_base_json,
            snapshot_json = excluded.snapshot_json,
            updated_at = excluded.updated_at
        """,
        (
            snapshot.get("room_id"),
            int(snapshot.get("snapshot_version") or 1),
            snapshot.get("template_id"),
            snapshot.get("template_version"),
            snapshot.get("source_scenario_id"),
            snapshot.get("package_hash") or "",
            json_dumps(snapshot.get("time_base") or {}),
            json_dumps(snapshot),
            created_at,
            now,
        ),
    )


def _snapshot_card_news_values(
    card: Dict[str, Any],
    *,
    scenario_id: Optional[str],
    now: str,
    default_actor: str = "author",
) -> Dict[str, Any]:
    return {
        "card_id": card["card_id"],
        "variant_id": None,
        "kind": card.get("kind") or "RUMOR",
        "text": card.get("text"),
        "symbols_json": card.get("symbols") or [],
        "tags_json": card.get("tags") or [],
        "publisher_id": card.get("publisher_id") or default_actor,
        "published_at": None,
        "is_suppressed": 0,
        "suppression_reason": None,
        "truth_payload_json": card.get("truth_payload") or {},
        "image_uri": card.get("image_uri"),
        "image_anchor_id": card.get("image_anchor_id"),
        "preset_id": card.get("preset_id"),
        "rarity": card.get("rarity") or "COMMON",
        "faction": card.get("faction"),
        "created_at": now,
        "author_id": card.get("author_id") or default_actor,
        "parent_variant_id": None,
        "mutation_depth": 0,
        "influence_cost": 0.0,
        "risk_roll_json": {},
        "parent_card_id": card.get("parent_card_id"),
        "activation_prob": float(card.get("activation_prob", 1.0)),
        "scheduled_at": card.get("scheduled_at"),
        "success_criteria_json": card.get("success_criteria") or {},
        "failure_outcome_json": card.get("failure_outcome") or {},
        "scenario_id": scenario_id,
        "activated_at": None,
        "scenario_outcome": None,
    }


def _is_card_unperformed(conn: sqlite3.Connection, card_id: str) -> bool:
    row = conn.execute(
        "SELECT activated_at, scenario_outcome, is_suppressed FROM news WHERE card_id = ? AND variant_id IS NULL LIMIT 1",
        (card_id,),
    ).fetchone()
    if row is None:
        return True
    data = dict(row)
    if data.get("activated_at") or data.get("scenario_outcome"):
        return False
    variant = conn.execute(
        "SELECT 1 FROM news WHERE card_id = ? AND variant_id IS NOT NULL LIMIT 1",
        (card_id,),
    ).fetchone()
    if variant is not None:
        return False
    if table_exists(conn, "events"):
        for event_type in _SETTLED_EVENTS:
            hit = conn.execute(
                "SELECT 1 FROM events WHERE event_type = ? AND json_extract(payload_json, '$.card_id') = ? LIMIT 1",
                (event_type, card_id),
            ).fetchone()
            if hit is not None:
                return False
    return True


def _insert_candidates(conn: sqlite3.Connection, snapshot: Dict[str, Any], *, now: str, replace: bool) -> int:
    if replace:
        conn.execute("DELETE FROM world_card_variants")
    count = 0
    scenario_id = snapshot.get("source_scenario_id")
    sql = (
        "INSERT OR REPLACE INTO world_card_variants ("
        "card_id, variant_id, parent_variant_id, scenario_id, phase, source, kind, text, author_id, "
        "mutation_depth, influence_cost, risk_roll_json, symbols_json, tags_json, truth_payload_json, "
        "image_uri, image_anchor_id, rarity, faction, metadata_json, extensions_json, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    for card in snapshot.get("cards") or []:
        for variant in card.get("variants") or []:
            if replace:
                conn.execute(sql, _candidate_params(variant, scenario_id, now))
            else:
                conn.execute(
                    sql.replace("INSERT OR REPLACE", "INSERT OR IGNORE"),
                    _candidate_params(variant, scenario_id, now),
                )
            count += 1
    return count


def _candidate_params(variant: Dict[str, Any], scenario_id: Optional[str], now: str) -> tuple:
    return (
        variant.get("card_id"),
        variant.get("variant_id"),
        variant.get("parent_variant_id"),
        scenario_id,
        "prewritten",
        variant.get("source") or "template",
        variant.get("kind"),
        variant.get("text") or "",
        variant.get("author_id"),
        int(variant.get("mutation_depth") or 0),
        float(variant.get("influence_cost") or 0.0),
        json_dumps(variant.get("risk_roll") or {}),
        json_dumps(variant.get("symbols") or []),
        json_dumps(variant.get("tags") or []),
        json_dumps(variant.get("truth_payload") or {}),
        variant.get("image_uri"),
        variant.get("image_anchor_id"),
        variant.get("rarity"),
        variant.get("faction"),
        json_dumps(variant.get("metadata") or {}),
        json_dumps(variant.get("extensions") or {}),
        now,
    )


def _apply_snapshot_locked(
    conn: sqlite3.Connection,
    snapshot: Dict[str, Any],
    *,
    mode: str,
    previous_snapshot: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Apply one snapshot to the room database inside the caller's transaction."""

    now = utc_now_iso()
    scenario_id = snapshot.get("source_scenario_id")
    new_cards = {card["card_id"]: card for card in (snapshot.get("cards") or [])}
    old_cards = {card["card_id"]: card for card in ((previous_snapshot or {}).get("cards") or [])}
    inserted = updated = preserved_performed = removed = preserved_orphan = 0

    for card_id, card in new_cards.items():
        row = conn.execute(
            "SELECT card_id FROM news WHERE card_id = ? AND variant_id IS NULL LIMIT 1",
            (card_id,),
        ).fetchone()
        values = _snapshot_card_news_values(card, scenario_id=scenario_id, now=now)
        if row is None:
            insert_news_row(conn, values)
            inserted += 1
            continue
        if mode == "reload":
            if _is_card_unperformed(conn, card_id):
                conn.execute(
                    """
                    UPDATE news SET
                        kind = ?, text = ?, symbols_json = ?, tags_json = ?, truth_payload_json = ?,
                        image_uri = ?, image_anchor_id = ?, preset_id = ?, rarity = ?, faction = ?,
                        publisher_id = ?, author_id = ?, parent_card_id = ?, activation_prob = ?,
                        scheduled_at = ?, success_criteria_json = ?, failure_outcome_json = ?,
                        scenario_id = ?
                    WHERE card_id = ? AND variant_id IS NULL
                    """,
                    (
                        values["kind"],
                        values["text"],
                        json_dumps(values["symbols_json"]),
                        json_dumps(values["tags_json"]),
                        json_dumps(values["truth_payload_json"]),
                        values["image_uri"],
                        values["image_anchor_id"],
                        values["preset_id"],
                        values["rarity"],
                        values["faction"],
                        values["publisher_id"],
                        values["author_id"],
                        values["parent_card_id"],
                        values["activation_prob"],
                        values["scheduled_at"],
                        json_dumps(values["success_criteria_json"]),
                        json_dumps(values["failure_outcome_json"]),
                        values["scenario_id"],
                        card_id,
                    ),
                )
                updated += 1
            else:
                preserved_performed += 1
        # "ensure" mode never overwrites a row that is already running.

    if mode == "reload":
        for card_id in old_cards:
            if card_id in new_cards:
                continue
            if _is_card_unperformed(conn, card_id):
                conn.execute("DELETE FROM news WHERE card_id = ? AND variant_id IS NULL", (card_id,))
                removed += 1
            else:
                preserved_orphan += 1

    # Legacy adoption: the old copy path copied prewritten variants into the
    # room's ``news`` table.  Rows with no emitted/delivered/broadcast artifact
    # were never performed, so move them back to the candidate table; otherwise
    # they would keep blocking list_pending_scenario_cards / has_variant.
    migrated_legacy = 0
    if (
        mode == "ensure"
        and previous_snapshot is None
        and (snapshot.get("time_base") or {}).get("source") == "adopted_existing_room"
    ):
        cards_by_id = {card["card_id"]: card for card in (snapshot.get("cards") or [])}
        legacy_variants = [
            dict(r) for r in conn.execute("SELECT * FROM news WHERE variant_id IS NOT NULL ORDER BY rowid ASC").fetchall()
        ]
        if legacy_variants:
            performed: set[str] = set()
            if table_exists(conn, "events"):
                event_types = (*_EMITTED_EVENTS, *_DELIVERED_EVENTS, *_BROADCAST_EVENTS)
                marks = ",".join("?" for _ in event_types)
                for ev in conn.execute(
                    f"SELECT payload_json FROM events WHERE event_type IN ({marks})", event_types
                ).fetchall():
                    vid = _parse_payload(ev["payload_json"]).get("variant_id")
                    if vid:
                        performed.add(str(vid))
            if table_exists(conn, "news_deliveries"):
                for row in conn.execute("SELECT DISTINCT variant_id FROM news_deliveries").fetchall():
                    if row["variant_id"]:
                        performed.add(str(row["variant_id"]))
            for row in legacy_variants:
                vid = row["variant_id"]
                card = cards_by_id.get(row["card_id"])
                if vid in performed or card is None:
                    continue
                card.setdefault("variants", []).append(
                    {
                        "local_id": vid,
                        "variant_id": vid,
                        "card_local_id": card["local_id"],
                        "card_id": card["card_id"],
                        "parent_variant_local_id": row.get("parent_variant_id"),
                        "parent_variant_id": row.get("parent_variant_id"),
                        "phase": "prewritten",
                        "source": "template",
                        "kind": row.get("kind"),
                        "text": row.get("text") or "",
                        "author_id": row.get("author_id"),
                        "symbols": json_obj(row.get("symbols_json"), []),
                        "tags": json_obj(row.get("tags_json"), []),
                        "truth_payload": json_obj(row.get("truth_payload_json"), {}),
                        "image_uri": row.get("image_uri"),
                        "image_anchor_id": row.get("image_anchor_id"),
                        "preset_id": row.get("preset_id"),
                        "publisher_id": row.get("publisher_id"),
                        "rarity": row.get("rarity") or "COMMON",
                        "faction": row.get("faction"),
                        "mutation_depth": int(row.get("mutation_depth") or 0),
                        "influence_cost": float(row.get("influence_cost") or 0.0),
                        "risk_roll": json_obj(row.get("risk_roll_json"), {}),
                        "metadata": {},
                        "extensions": {},
                    }
                )
                conn.execute(
                    "DELETE FROM news WHERE card_id = ? AND variant_id = ?",
                    (row["card_id"], vid),
                )
                migrated_legacy += 1

    candidates = _insert_candidates(conn, snapshot, now=now, replace=(mode == "reload"))
    return {
        "inserted": inserted,
        "updated": updated,
        "preserved_performed": preserved_performed,
        "removed": removed,
        "preserved_orphan": preserved_orphan,
        "candidates": candidates,
        "migrated_legacy_variants": migrated_legacy,
    }


def _apply_and_save(
    room_id: str,
    snapshot: Dict[str, Any],
    *,
    mode: str,
    previous_snapshot: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    with _room_scope(room_id):
        conn = _room_conn(room_id)
        previous_created_at = (previous_snapshot or {}).get("created_at")
        if not table_exists(conn, "news"):
            # prepare_room_world_template may legitimately run before the room
            # engine has created the news/ledger schema.  Persist the snapshot;
            # initialize_db will apply it once the schema exists.
            with immediate_transaction(conn):
                _save_snapshot_row(conn, snapshot, existing_created_at=previous_created_at)
            return {
                "applied": False,
                "inserted": 0,
                "updated": 0,
                "preserved_performed": 0,
                "removed": 0,
                "preserved_orphan": 0,
                "candidates": 0,
            }
        with immediate_transaction(conn):
            counts = _apply_snapshot_locked(
                conn, snapshot, mode=mode, previous_snapshot=previous_snapshot
            )
            _save_snapshot_row(conn, snapshot, existing_created_at=previous_created_at)
        result = {"applied": True}
        result.update(counts)
        return result


# ---------------------------------------------------------------------------
# Snapshot reads
# ---------------------------------------------------------------------------


def _load_snapshot_row(room_id: str) -> Optional[Dict[str, Any]]:
    with _room_scope(room_id):
        conn = _room_conn(room_id, ensure_schema=False)
        if not table_exists(conn, "room_world_template_snapshot"):
            return None
        row = conn.execute(
            "SELECT * FROM room_world_template_snapshot WHERE room_id = ? LIMIT 1",
            (str(room_id),),
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        snapshot = json_obj(data.get("snapshot_json"), None)
        if not isinstance(snapshot, dict):
            return None
        snapshot.setdefault("room_id", str(room_id))
        snapshot.setdefault("created_at", data.get("created_at"))
        snapshot.setdefault("updated_at", data.get("updated_at"))
        snapshot.setdefault("time_base", json_obj(data.get("time_base_json"), {}))
        snapshot.setdefault("template_id", data.get("template_id"))
        snapshot.setdefault("template_version", data.get("template_version"))
        snapshot.setdefault("source_scenario_id", data.get("source_scenario_id"))
        snapshot.setdefault("package_hash", data.get("package_hash"))
        return snapshot


def get_room_snapshot(room_id: str) -> Optional[Dict[str, Any]]:
    """Return the room's frozen snapshot, or ``None`` for unbound/legacy rooms."""

    if not _room_available(room_id):
        return None
    try:
        return _load_snapshot_row(room_id)
    except Exception:
        _log.exception("failed to read room world-template snapshot for %s", room_id)
        return None


def get_room_store_items(room_id: str) -> Optional[List[Dict[str, Any]]]:
    """Store items pinned in the room snapshot (``None`` when no snapshot)."""

    snapshot = get_room_snapshot(room_id)
    if snapshot is None:
        return None
    items = snapshot.get("store_items")
    return items if isinstance(items, list) else []


def get_room_narrative_meta(room_id: str) -> Optional[Dict[str, Any]]:
    snapshot = get_room_snapshot(room_id)
    if snapshot is None:
        return None
    return {
        "room_id": str(room_id),
        "template_id": snapshot.get("template_id"),
        "template_version": snapshot.get("template_version"),
        "source_scenario_id": snapshot.get("source_scenario_id"),
        "package_hash": snapshot.get("package_hash"),
        "time_base": snapshot.get("time_base") or {},
        "background_story": snapshot.get("background_story") or "",
        "worldview": snapshot.get("worldview") or {},
        "store_items": snapshot.get("store_items") or [],
        "created_at": snapshot.get("created_at"),
        "updated_at": snapshot.get("updated_at"),
    }


def list_room_prewritten_variants(
    room_id: str, *, card_id: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Read author-prewritten text candidates from the room database.

    These are never runtime/performed versions.  Each item carries
    ``phase='prewritten'`` and ``source='template'``.
    """

    if not _room_available(room_id):
        return []
    with _room_scope(room_id):
        conn = _room_conn(room_id, ensure_schema=False)
        if not table_exists(conn, "world_card_variants"):
            return []
        if card_id:
            rows = conn.execute(
                "SELECT * FROM world_card_variants WHERE card_id = ? ORDER BY rowid ASC",
                (card_id,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM world_card_variants ORDER BY rowid ASC").fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            out.append(
                {
                    "card_id": data["card_id"],
                    "variant_id": data["variant_id"],
                    "parent_variant_id": data.get("parent_variant_id"),
                    "local_id": data["variant_id"],
                    "phase": data.get("phase") or "prewritten",
                    "source": data.get("source") or "template",
                    "kind": data.get("kind"),
                    "text": data.get("text") or "",
                    "author_id": data.get("author_id"),
                    "mutation_depth": int(data.get("mutation_depth") or 0),
                    "influence_cost": float(data.get("influence_cost") or 0.0),
                    "risk_roll": json_obj(data.get("risk_roll_json"), {}),
                    "symbols": json_obj(data.get("symbols_json"), []),
                    "tags": json_obj(data.get("tags_json"), []),
                    "truth_payload": json_obj(data.get("truth_payload_json"), {}),
                    "image_uri": data.get("image_uri"),
                    "image_anchor_id": data.get("image_anchor_id"),
                    "rarity": data.get("rarity"),
                    "faction": data.get("faction"),
                    "metadata": json_obj(data.get("metadata_json"), {}),
                    "extensions": json_obj(data.get("extensions_json"), {}),
                    "scenario_id": data.get("scenario_id"),
                    "created_at": data.get("created_at"),
                }
            )
        return out


# ---------------------------------------------------------------------------
# Lifecycle (explicit artifacts, never variant-count inference)
# ---------------------------------------------------------------------------


def _parse_payload(raw: Any) -> Dict[str, Any]:
    value = json_obj(raw, {})
    return value if isinstance(value, dict) else {}


def get_room_card_lifecycle(room_id: str) -> Dict[str, Any]:
    """Return explicit per-card lifecycle stages for one room.

    Stages are derived only from persisted artifacts:
    ``generated`` from runtime ``news`` variant rows, ``delivered`` from
    ``news_deliveries`` / delivery events, ``broadcast`` from broadcast events,
    and ``settled`` from ``scenario_outcome`` / ``news.scenario.settled``.
    Prewritten candidates are reported separately and never mark a card as
    generated or settled.
    """

    snapshot = get_room_snapshot(room_id) or {}
    snapshot_cards = {card["card_id"]: card for card in (snapshot.get("cards") or [])}
    with _room_scope(room_id):
        conn = _room_conn(room_id, ensure_schema=False)
        if not table_exists(conn, "news"):
            return {
                "room_id": str(room_id),
                "template_id": snapshot.get("template_id"),
                "template_version": snapshot.get("template_version"),
                "source_scenario_id": snapshot.get("source_scenario_id"),
                "package_hash": snapshot.get("package_hash"),
                "time_base": snapshot.get("time_base") or {},
                "cards": [],
                "prewritten_variants": [],
                "summary": {"cards": 0, "draft": 0, "generated": 0, "delivered": 0, "broadcast": 0, "settled": 0},
            }
        main_rows = {
            r["card_id"]: dict(r)
            for r in conn.execute("SELECT * FROM news WHERE variant_id IS NULL ORDER BY rowid ASC").fetchall()
        }
        variant_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM news WHERE variant_id IS NOT NULL ORDER BY rowid ASC"
            ).fetchall()
        ]
        candidate_rows = list_room_prewritten_variants(room_id)
        delivery_rows: List[Dict[str, Any]] = []
        if table_exists(conn, "news_deliveries"):
            delivery_rows = [
                dict(r)
                for r in conn.execute("SELECT * FROM news_deliveries ORDER BY delivered_at ASC").fetchall()
            ]
        event_rows: List[Dict[str, Any]] = []
        if table_exists(conn, "events"):
            all_types = (*_EMITTED_EVENTS, *_DELIVERED_EVENTS, *_BROADCAST_EVENTS, *_SETTLED_EVENTS)
            marks = ",".join("?" for _ in all_types)
            event_rows = [
                dict(r)
                for r in conn.execute(
                    f"SELECT event_type, payload_json, occurred_at FROM events WHERE event_type IN ({marks}) ORDER BY occurred_at ASC",
                    all_types,
                ).fetchall()
            ]

    runtime_variants_by_card: Dict[str, List[Dict[str, Any]]] = {}
    variant_ids_by_card: Dict[str, List[str]] = {}
    for row in variant_rows:
        cid = row.get("card_id")
        if not cid:
            continue
        runtime_variants_by_card.setdefault(cid, []).append(row)
        variant_ids_by_card.setdefault(cid, []).append(row["variant_id"])

    deliveries_by_card: Dict[str, List[Dict[str, Any]]] = {}
    for row in delivery_rows:
        cid = row.get("card_id")
        if cid:
            deliveries_by_card.setdefault(cid, []).append(row)
        else:
            for card_cid, vids in variant_ids_by_card.items():
                if row.get("variant_id") in vids:
                    deliveries_by_card.setdefault(card_cid, []).append(row)

    broadcasts_by_card: Dict[str, List[Dict[str, Any]]] = {}
    delivered_events_by_card: Dict[str, List[Dict[str, Any]]] = {}
    settled_events_by_card: Dict[str, Dict[str, Any]] = {}
    emitted_events_by_card: Dict[str, List[Dict[str, Any]]] = {}
    for row in event_rows:
        etype = str(row.get("event_type") or "")
        payload = _parse_payload(row.get("payload_json"))
        cid = payload.get("card_id") or ""
        vid = payload.get("variant_id") or ""
        target = str(cid)
        if not target and vid:
            for card_cid, vids in variant_ids_by_card.items():
                if vid in vids:
                    target = card_cid
                    break
        if not target:
            continue
        item = {
            "event_type": etype,
            "occurred_at": row.get("occurred_at"),
            "variant_id": vid or None,
            "payload": payload,
        }
        if etype in _BROADCAST_EVENTS:
            broadcasts_by_card.setdefault(target, []).append(item)
        elif etype in _DELIVERED_EVENTS:
            delivered_events_by_card.setdefault(target, []).append(item)
        elif etype in _SETTLED_EVENTS:
            settled_events_by_card[target] = item
        elif etype in _EMITTED_EVENTS:
            emitted_events_by_card.setdefault(target, []).append(item)

    candidates_by_card: Dict[str, List[Dict[str, Any]]] = {}
    for candidate in candidate_rows:
        candidates_by_card.setdefault(candidate["card_id"], []).append(candidate)

    ordered_ids: List[str] = []
    for card in snapshot.get("cards") or []:
        cid = card["card_id"]
        if cid not in ordered_ids:
            ordered_ids.append(cid)
    for cid in main_rows:
        if cid not in ordered_ids:
            ordered_ids.append(cid)

    cards_out: List[Dict[str, Any]] = []
    summary = {"cards": 0, "draft": 0, "generated": 0, "delivered": 0, "broadcast": 0, "settled": 0}
    for cid in ordered_ids:
        row = main_rows.get(cid) or {}
        snap_card = snapshot_cards.get(cid) or {}
        runtime_variants = runtime_variants_by_card.get(cid, [])
        deliveries = deliveries_by_card.get(cid, [])
        deliveries_events = delivered_events_by_card.get(cid, [])
        broadcasts = broadcasts_by_card.get(cid, [])
        emitted_events = emitted_events_by_card.get(cid, [])
        settled_event = settled_events_by_card.get(cid)
        prewritten = candidates_by_card.get(cid, [])
        outcome = row.get("scenario_outcome") or (settled_event or {}).get("payload", {}).get("outcome")
        stages = {
            "draft": bool(snap_card or prewritten or row),
            "generated": bool(runtime_variants),
            "delivered": bool(deliveries or deliveries_events),
            "broadcast": bool(broadcasts),
            "settled": bool(outcome) or settled_event is not None,
        }
        if stages["settled"]:
            stage = "settled"
        elif stages["broadcast"]:
            stage = "broadcast"
        elif stages["delivered"]:
            stage = "delivered"
        elif stages["generated"]:
            stage = "generated"
        elif stages["draft"]:
            stage = "draft"
        else:
            stage = "unknown"
        settled_at = None
        if settled_event is not None:
            settled_at = settled_event.get("occurred_at")
        elif outcome and row.get("activated_at"):
            settled_at = row.get("activated_at")
        summary["cards"] += 1
        summary["draft"] += 1 if stages["draft"] else 0
        summary["generated"] += 1 if stages["generated"] else 0
        summary["delivered"] += 1 if stages["delivered"] else 0
        summary["broadcast"] += 1 if stages["broadcast"] else 0
        summary["settled"] += 1 if stages["settled"] else 0
        cards_out.append(
            {
                "card_id": cid,
                "local_id": snap_card.get("local_id"),
                "kind": row.get("kind") or snap_card.get("kind"),
                "text": row.get("text") if row else snap_card.get("text"),
                "parent_card_id": row.get("parent_card_id") if row else snap_card.get("parent_card_id"),
                "scheduled_at": row.get("scheduled_at") if row else snap_card.get("scheduled_at"),
                "stage": stage,
                "stages": stages,
                "outcome": outcome,
                "settled_at": settled_at,
                "runtime_state": {
                    "activated_at": row.get("activated_at"),
                    "scenario_outcome": row.get("scenario_outcome"),
                    "is_suppressed": bool(row.get("is_suppressed")) if row else False,
                },
                "prewritten_variants": prewritten,
                "runtime_variants": [
                    {
                        "variant_id": v["variant_id"],
                        "text": v.get("text") or "",
                        "author_id": v.get("author_id"),
                        "created_at": v.get("created_at"),
                        "phase": "runtime",
                        "source": "runtime",
                    }
                    for v in runtime_variants
                ],
                "deliveries": deliveries,
                "delivered_events": deliveries_events,
                "broadcasts": broadcasts,
                "emitted_events": emitted_events,
                "settlement": (
                    {
                        "outcome": outcome,
                        "variant_id": (settled_event or {}).get("payload", {}).get("variant_id"),
                        "settled_at": settled_at,
                    }
                    if stages["settled"]
                    else None
                ),
                "counts": {
                    "prewritten_variants": len(prewritten),
                    "runtime_variants": len(runtime_variants),
                },
            }
        )
    return {
        "room_id": str(room_id),
        "template_id": snapshot.get("template_id"),
        "template_version": snapshot.get("template_version"),
        "source_scenario_id": snapshot.get("source_scenario_id"),
        "package_hash": snapshot.get("package_hash"),
        "time_base": snapshot.get("time_base") or {},
        "cards": cards_out,
        "prewritten_variants": candidate_rows,
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# Initialization / explicit prepare / reload
# ---------------------------------------------------------------------------


def _ensure_room_template_schema(conn: sqlite3.Connection) -> None:
    init_world_template_room_schema(conn)


def initialize_room_world_template(room_id: str) -> Optional[Dict[str, Any]]:
    """Called from ``RoomEngine.initialize_db``.

    Returns ``None`` when the room is not bound to any template and has no
    snapshot (the engine then keeps its legacy default-news seed).
    """

    if not _room_available(room_id):
        return None
    with _room_scope(room_id):
        conn = _room_conn(room_id)
        _ensure_room_template_schema(conn)
        existing = _load_snapshot_row(room_id)
        if existing is not None:
            counts = _apply_and_save(
                room_id,
                existing,
                mode="ensure",
                previous_snapshot=existing,
            )
            return {
                "mode": "snapshot_existing",
                "snapshot": existing,
                "counts": counts,
            }
        meta = load_room_meta(room_id)
        scenario_id = meta.game_settings.scenario_id if meta is not None else None
        if not scenario_id:
            return None

        # Legacy rooms already running scenario cards: adopt them rather than
        # re-reading a possibly hot-edited global authoring copy.
        existing_rows = conn.execute(
            "SELECT COUNT(*) AS cnt FROM news WHERE scenario_id = ? AND variant_id IS NULL",
            (scenario_id,),
        ).fetchone()
        legacy_count = int(existing_rows["cnt"]) if existing_rows is not None else 0
        time_base = build_time_base(room_id)
        if legacy_count > 0:
            start_raw = meta.game_started_at if meta is not None else None
            try:
                start_iso = parse_iso_utc(start_raw).isoformat() if start_raw else utc_now_iso()
            except ValueError:
                start_iso = utc_now_iso()
            adoption_time_base = {
                "logical_start_utc": start_iso,
                "game_started_at": start_raw,
                "source": "adopted_existing_room",
            }
            snapshot = _capture_from_existing_room(room_id, scenario_id, adoption_time_base)
            counts = _apply_and_save(
                room_id, snapshot, mode="ensure", previous_snapshot=None
            )
            return {
                "mode": "adopted_existing",
                "snapshot": snapshot,
                "counts": counts,
            }

        try:
            snapshot = _capture_from_scenario(room_id, scenario_id, time_base)
        except Exception:
            _log.exception(
                "room %s: failed to capture scenario %s; storing an empty snapshot",
                room_id,
                scenario_id,
            )
            snapshot = _build_snapshot_from_package(
                room_id,
                {},
                scope_id=scenario_id,
                time_base=time_base,
                source_scenario_id=scenario_id,
                validate=False,
            )
            snapshot["template_id"] = scenario_id
            snapshot["template"] = {
                "template_id": scenario_id,
                "version": None,
                "name": scenario_id,
                "description": "",
            }
        counts = _apply_and_save(room_id, snapshot, mode="ensure", previous_snapshot=None)
        return {
            "mode": "captured_from_scenario",
            "snapshot": snapshot,
            "counts": counts,
        }


def prepare_room_world_template(
    room_id: str,
    *,
    scenario_id: Optional[str] = None,
    template_id: Optional[str] = None,
    template_version: Optional[int] = None,
    package: Any = None,
    time_base: Any = None,
    actor_id: str = "author",
    rebase: bool = False,
    reload: bool = True,
) -> Dict[str, Any]:
    """Pin a template/package into a room (or explicitly reload it).

    * Before a room has ever opened, this may run with only room metadata
      present; the snapshot is saved and applied by ``initialize_db``.
    * On an existing snapshot, this is an explicit reload: the time base is
      preserved unless ``rebase=True``; performed cards are never rewritten and
      are retained even if removed from the new template.
    """

    if package is None and not template_id and not scenario_id:
        raise ValueError("one of package, template_id or scenario_id is required")
    if not _room_available(room_id):
        raise ValueError(f"room {room_id!r} does not exist")
    with _room_scope(room_id):
        previous = _load_snapshot_row(room_id)
        if time_base is not None:
            resolved_time_base = _normalize_time_base(room_id, time_base)
        elif previous is not None and not rebase:
            resolved_time_base = previous.get("time_base") or build_time_base(room_id)
        else:
            resolved_time_base = build_time_base(room_id)

        if package is not None:
            snapshot = _capture_from_package(room_id, package, resolved_time_base)
            snapshot["template_id"] = snapshot.get("template_id") or "package"
            source = "package"
        elif template_id:
            snapshot = _capture_from_template(
                room_id, template_id, template_version, resolved_time_base
            )
            source = "template"
        else:
            scenario_id = str(scenario_id).strip()
            snapshot = _capture_from_scenario(room_id, scenario_id, resolved_time_base)
            source = "scenario"

        mode = "reload" if previous is not None else "ensure"
        counts = _apply_and_save(
            room_id,
            snapshot,
            mode=mode,
            previous_snapshot=previous,
        )
        snapshot["created_at"] = (previous or {}).get("created_at") or snapshot.get("created_at")
        return {
            "ok": True,
            "action": "reloaded" if previous is not None else "prepared",
            "source": source,
            "mode": mode,
            "snapshot": snapshot,
            "previous": {
                "template_id": (previous or {}).get("template_id"),
                "template_version": (previous or {}).get("template_version"),
                "package_hash": (previous or {}).get("package_hash"),
            }
            if previous is not None
            else None,
            "counts": counts,
        }


def reload_room_world_template(
    room_id: str,
    *,
    scenario_id: Optional[str] = None,
    template_id: Optional[str] = None,
    template_version: Optional[int] = None,
    package: Any = None,
    time_base: Any = None,
    actor_id: str = "author",
    rebase: bool = False,
) -> Dict[str, Any]:
    """Explicit reload: hot edits only reach a running room through this call."""

    if package is None and not template_id and not scenario_id:
        meta = load_room_meta(room_id)
        scenario_id = meta.game_settings.scenario_id if meta is not None else None
        if not scenario_id:
            raise ValueError("room has no bound scenario; pass scenario_id/template_id/package")
    return prepare_room_world_template(
        room_id,
        scenario_id=scenario_id,
        template_id=template_id,
        template_version=template_version,
        package=package,
        time_base=time_base,
        actor_id=actor_id,
        rebase=rebase,
        reload=True,
    )


__all__ = [
    "build_time_base",
    "get_room_card_lifecycle",
    "get_room_narrative_meta",
    "get_room_snapshot",
    "get_room_store_items",
    "initialize_room_world_template",
    "list_room_prewritten_variants",
    "prepare_room_world_template",
    "reload_room_world_template",
]
