"""Legacy-room adoption helpers for world templates.

Kept separate from ``world_template_room.py`` so both files stay within the
1200-line review budget and the migration path is easy to audit:

* ``capture_existing_room_snapshot`` adopts the main cards a pre-snapshot room
  is already running (not a possibly hot-edited global authoring copy);
* ``migrate_legacy_prewritten_variants`` moves prewritten variants that the old
  copy path wrote into ``news`` back into the candidate table when no
  emitted/delivered/broadcast artifact proves they were performed.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

from ifrontier.app.room_meta import load_room_meta
from ifrontier.infra.sqlite.db import get_connection, room_id_var
from ifrontier.infra.sqlite.world_template import json_obj, table_exists, utc_now_iso
from ifrontier.services import world_template as world_template_store
from ifrontier.services.world_template_common import parse_iso_utc


@contextmanager
def _room_scope(room_id: str) -> Iterator[None]:
    token = room_id_var.set(str(room_id))
    try:
        yield
    finally:
        room_id_var.reset(token)


def _room_conn(room_id: str) -> sqlite3.Connection:
    conn = get_connection()
    if getattr(conn, "row_factory", None) is None:
        conn.row_factory = sqlite3.Row
    return conn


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


def _parse_payload(raw: Any) -> Dict[str, Any]:
    value = json_obj(raw, {})
    return value if isinstance(value, dict) else {}


def capture_existing_room_snapshot(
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



def migrate_legacy_prewritten_variants(
    conn: sqlite3.Connection,
    snapshot: Dict[str, Any],
    *,
    event_types: tuple[str, ...],
) -> int:
    """Move never-performed prewritten variants out of ``news``.

    Returns the number of migrated candidate rows.  Runtime rows with an
    emitted/delivered/broadcast artifact or a delivery stay in ``news``.
    """
    # Legacy adoption: the old copy path copied prewritten variants into the
    # room's ``news`` table.  Rows with no emitted/delivered/broadcast artifact
    # were never performed, so move them back to the candidate table; otherwise
    # they would keep blocking list_pending_scenario_cards / has_variant.
    migrated_legacy = 0
    cards_by_id = {card["card_id"]: card for card in (snapshot.get("cards") or [])}
    legacy_variants = [
        dict(r) for r in conn.execute("SELECT * FROM news WHERE variant_id IS NOT NULL ORDER BY rowid ASC").fetchall()
    ]
    if legacy_variants:
        performed: set[str] = set()
        if table_exists(conn, "events"):
            event_types = tuple(event_types)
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
    return migrated_legacy
