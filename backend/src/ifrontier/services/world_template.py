"""Authoring-side world-template operations on the global studio database.

Responsibilities
----------------
* Export/import versioned world packages for authoring scenarios (v2 format,
  v1 compatible).  Imports validate first and write atomically; local package
  ids are mapped to deterministic scenario-scoped instance ids.
* Draft / immutable published template versions.
* Scenario metadata, schedules, extension/metadata storage and cleanup.

Runtime room snapshotting lives in ``world_template_room.py``; package
validation and pure remapping live in ``world_template_package.py`` /
``world_template_common.py``.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from ifrontier.infra.sqlite.world_template import (
    global_connection as _global_connection,
    immediate_transaction,
    init_world_template_global_schema,
    insert_news_row as _insert_news,
    json_dumps,
    json_obj as _json_obj,
    open_global_world_conn,
    parse_json as db_parse_json,
    utc_now_iso,
)
from ifrontier.services.world_template_common import (
    WorldPackageError,
    WorldScenarioConflictError,
    WorldTemplateError,
    WorldTemplateNotFoundError,
    card_instance_id,
    chain_node_instance_id,
    deep_copy,
    materialize_world_package,
    package_content_hash,
    parse_iso_utc,
    reverse_remap_references,
    strip_chain_node_instance_id,
    variant_instance_id,
)
from ifrontier.services.world_template_package import (
    normalize_world_package,
    validate_world_package,
)


def _row_to_dict(row: Any) -> Dict[str, Any]:
    if row is None:
        return {}
    return dict(row)


# ---------------------------------------------------------------------------
# Scenario metadata / export
# ---------------------------------------------------------------------------


def _read_scenario_meta_row(c: sqlite3.Connection, scenario_id: str) -> Optional[Dict[str, Any]]:
    row = c.execute(
        "SELECT * FROM news_scenario_meta WHERE scenario_id = ? LIMIT 1",
        (scenario_id,),
    ).fetchone()
    return _row_to_dict(row) if row is not None else None


def get_scenario_meta(scenario_id: str, *, conn: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
    """Return scenario metadata in the legacy ``NewsScenarioMetaResponse`` shape."""

    with _global_connection(conn) as c:
        row = _read_scenario_meta_row(c, scenario_id)
        meta_extra = c.execute(
            "SELECT metadata_json FROM world_scenario_metadata WHERE scenario_id = ? AND entity_kind = 'scenario' AND entity_id = ? LIMIT 1",
            (scenario_id, scenario_id),
        ).fetchone()
        metadata = _json_obj(meta_extra["metadata_json"], {}) if meta_extra is not None else {}
        if row is None:
            return {
                "scenario_id": scenario_id,
                "background_story": "",
                "worldview": {
                    "featured_symbols": [],
                    "market_open_note": "",
                    "market_close_note": "",
                    "holiday_note": "",
                    "overview_note": "",
                },
                "news_store_items": [],
                "metadata": metadata if isinstance(metadata, dict) else {},
                "created_at": None,
                "updated_at": None,
            }
        worldview = _json_obj(row.get("worldview_json"), {})
        store_items = _json_obj(row.get("news_store_items_json"), [])
        return {
            "scenario_id": scenario_id,
            "background_story": str(row.get("background_story") or ""),
            "worldview": worldview if isinstance(worldview, dict) else {},
            "news_store_items": store_items if isinstance(store_items, list) else [],
            "metadata": metadata if isinstance(metadata, dict) else {},
            "created_at": row.get("created_at") or None,
            "updated_at": row.get("updated_at") or None,
        }


def delete_scenario(scenario_id: str, *, conn: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
    """Delete every authoring artifact belonging to one scenario."""

    with _global_connection(conn) as c:
        with immediate_transaction(c):
            c.execute("DELETE FROM news WHERE scenario_id = ?", (scenario_id,))
            c.execute("DELETE FROM news_scenario_meta WHERE scenario_id = ?", (scenario_id,))
            c.execute("DELETE FROM world_scenario_ref_map WHERE scenario_id = ?", (scenario_id,))
            c.execute("DELETE FROM world_scenario_card_schedules WHERE scenario_id = ?", (scenario_id,))
            c.execute("DELETE FROM world_scenario_metadata WHERE scenario_id = ?", (scenario_id,))
            c.execute("DELETE FROM world_scenario_templates WHERE scenario_id = ?", (scenario_id,))
        return {"ok": True, "deleted": scenario_id}


def _scenario_reverse_maps(
    c: sqlite3.Connection, scenario_id: str
) -> Tuple[Dict[str, str], Dict[str, str], List[Dict[str, Any]]]:
    """Return (instance->local card, instance->local variant, local->instance rows)."""

    rows = [
        dict(r)
        for r in c.execute(
            "SELECT entity_kind, scope, local_id, instance_id FROM world_scenario_ref_map WHERE scenario_id = ?",
            (scenario_id,),
        ).fetchall()
    ]
    card_rev = {r["instance_id"]: r["local_id"] for r in rows if r["entity_kind"] == "card"}
    variant_rev = {r["instance_id"]: r["local_id"] for r in rows if r["entity_kind"] == "variant"}
    return card_rev, variant_rev, rows


def _export_scenario_package(c: sqlite3.Connection, scenario_id: str) -> Dict[str, Any]:
    meta_row = _read_scenario_meta_row(c, scenario_id)
    card_rows = [
        dict(r)
        for r in c.execute(
            "SELECT * FROM news WHERE scenario_id = ? AND variant_id IS NULL ORDER BY rowid ASC",
            (scenario_id,),
        ).fetchall()
    ]
    variant_rows = [
        dict(r)
        for r in c.execute(
            "SELECT * FROM news WHERE scenario_id = ? AND variant_id IS NOT NULL ORDER BY rowid ASC",
            (scenario_id,),
        ).fetchall()
    ]
    card_rev, variant_rev, _ref_rows = _scenario_reverse_maps(c, scenario_id)
    for row in card_rows:
        card_rev.setdefault(row["card_id"], row["card_id"])
    for row in variant_rows:
        variant_rev.setdefault(row["variant_id"], row["variant_id"])

    metadata_rows = {
        (r["entity_kind"], r["entity_id"]): _json_obj(r["metadata_json"], {})
        for r in c.execute(
            "SELECT entity_kind, entity_id, metadata_json FROM world_scenario_metadata WHERE scenario_id = ?",
            (scenario_id,),
        ).fetchall()
    }
    schedule_rows = {
        r["card_id"]: {
            "schedule": _json_obj(r["schedule_json"], None),
            "preview_scheduled_at": r["preview_scheduled_at"],
        }
        for r in c.execute(
            "SELECT card_id, schedule_json, preview_scheduled_at FROM world_scenario_card_schedules WHERE scenario_id = ?",
            (scenario_id,),
        ).fetchall()
    }
    registry = _row_to_dict(
        c.execute(
            "SELECT * FROM world_scenario_templates WHERE scenario_id = ? LIMIT 1",
            (scenario_id,),
        ).fetchone()
    )

    variants_by_card: Dict[str, List[Dict[str, Any]]] = {}
    for vrow in variant_rows:
        variants_by_card.setdefault(vrow["card_id"], []).append(vrow)

    def _variant_local_id(variant_id: Any) -> Optional[str]:
        if variant_id is None:
            return None
        if variant_id in variant_rev:
            return variant_rev[variant_id]
        if isinstance(variant_id, str) and variant_id.startswith("external:"):
            return variant_id
        return "external:" + str(variant_id)

    def _export_variant(vrow: Dict[str, Any], card_local: str) -> Dict[str, Any]:
        v_local = variant_rev.get(vrow["variant_id"], vrow["variant_id"])
        parent_local = _variant_local_id(vrow.get("parent_variant_id"))
        metadata = metadata_rows.get(("variant", vrow["variant_id"]), {})
        extensions = metadata_rows.get(("variant_extension", vrow["variant_id"]), {})
        out: Dict[str, Any] = {
            "local_id": v_local,
            "variant_id": v_local,
            "card_local_id": card_local,
            "card_id": card_local,
            "parent_variant_local_id": parent_local,
            "parent_variant_id": parent_local,
            "phase": "prewritten",
            "source": "template",
            "kind": vrow.get("kind"),
            "text": vrow.get("text") or "",
            "author_id": vrow.get("author_id"),
            "symbols": _json_obj(vrow.get("symbols_json"), []),
            "tags": _json_obj(vrow.get("tags_json"), []),
            "truth_payload": _json_obj(vrow.get("truth_payload_json"), {}),
            "image_uri": vrow.get("image_uri"),
            "image_anchor_id": vrow.get("image_anchor_id"),
            "preset_id": vrow.get("preset_id"),
            "publisher_id": vrow.get("publisher_id"),
            "rarity": vrow.get("rarity") or "COMMON",
            "faction": vrow.get("faction"),
            "mutation_depth": int(vrow.get("mutation_depth") or 0),
            "influence_cost": float(vrow.get("influence_cost") or 0.0),
            "risk_roll": _json_obj(vrow.get("risk_roll_json"), {}),
            "metadata": reverse_remap_references(metadata, card_rev),
        }
        if isinstance(extensions, dict):
            for key, value in extensions.items():
                out.setdefault(key, reverse_remap_references(value, card_rev))
        return out

    cards_out: List[Dict[str, Any]] = []
    for row in card_rows:
        card_id = row["card_id"]
        local_id = card_rev.get(card_id, card_id)
        parent_instance = row.get("parent_card_id")
        if parent_instance is None:
            parent_local = None
        elif parent_instance in card_rev:
            parent_local = card_rev[parent_instance]
        elif isinstance(parent_instance, str) and parent_instance.startswith("external:"):
            parent_local = parent_instance
        else:
            parent_local = "external:" + str(parent_instance)

        sched = schedule_rows.get(card_id)
        preview_scheduled_at: Optional[str] = None
        schedule: Optional[Dict[str, Any]] = None
        if sched is not None and isinstance(sched.get("schedule"), dict):
            schedule = sched["schedule"]
            preview_scheduled_at = sched.get("preview_scheduled_at") or row.get("scheduled_at")
        elif row.get("scheduled_at"):
            try:
                at = parse_iso_utc(row["scheduled_at"]).isoformat()
            except ValueError:
                at = str(row["scheduled_at"])
            schedule = {"mode": "absolute", "at": at}
            preview_scheduled_at = at

        sc = _json_obj(row.get("success_criteria_json"), {})
        if not isinstance(sc, dict):
            sc = {}
        fo = _json_obj(row.get("failure_outcome_json"), {})
        if not isinstance(fo, dict):
            fo = {}
        metadata = metadata_rows.get(("card", card_id), {})
        extensions = metadata_rows.get(("card_extension", card_id), {})
        card_out: Dict[str, Any] = {
            "local_id": local_id,
            "card_id": local_id,
            "kind": row.get("kind"),
            "text": row.get("text"),
            "symbols": _json_obj(row.get("symbols_json"), []),
            "tags": _json_obj(row.get("tags_json"), []),
            "truth_payload": _json_obj(row.get("truth_payload_json"), {}),
            "image_uri": row.get("image_uri"),
            "image_anchor_id": row.get("image_anchor_id"),
            "preset_id": row.get("preset_id"),
            "publisher_id": row.get("publisher_id"),
            "author_id": row.get("author_id"),
            "rarity": row.get("rarity") or "COMMON",
            "faction": row.get("faction"),
            "parent_local_id": parent_local,
            "parent_card_id": parent_local,
            "activation_prob": float(row.get("activation_prob") if row.get("activation_prob") is not None else 1.0),
            "schedule": schedule,
            "scheduled_at": preview_scheduled_at,
            "success_criteria": reverse_remap_references(sc, card_rev),
            "failure_outcome": reverse_remap_references(fo, card_rev),
            "metadata": reverse_remap_references(metadata, card_rev),
            "variants": [
                _export_variant(vrow, local_id)
                for vrow in variants_by_card.get(card_id, [])
            ],
        }
        if isinstance(extensions, dict):
            for key, value in extensions.items():
                if key not in card_out:
                    card_out[key] = reverse_remap_references(value, card_rev)
        if card_out["success_criteria"] == {}:
            card_out["success_criteria"] = {}
        cards_out.append(card_out)

    # Store items: strip scenario-scoped chain node ids and reverse card refs.
    store_items_raw = _json_obj(meta_row.get("news_store_items_json"), []) if meta_row else []
    store_items_out: List[Dict[str, Any]] = []
    if isinstance(store_items_raw, list):
        for index, raw_item in enumerate(store_items_raw):
            if not isinstance(raw_item, dict):
                continue
            item = reverse_remap_references(deep_copy(raw_item), card_rev)
            for node in item.get("chain_tree") or []:
                if not isinstance(node, dict):
                    continue
                node_id = node.get("node_id")
                if isinstance(node_id, str):
                    node["node_id"] = strip_chain_node_instance_id(scenario_id, index, node_id)
                parent_node_id = node.get("parent_node_id")
                if isinstance(parent_node_id, str):
                    node["parent_node_id"] = strip_chain_node_instance_id(scenario_id, index, parent_node_id)
            store_items_out.append(item)

    metadata_out = metadata_rows.get(("scenario", scenario_id), {})
    if not isinstance(metadata_out, dict) or not metadata_out:
        metadata_out = _json_obj(registry.get("metadata_json"), {}) if registry else {}
    if not isinstance(metadata_out, dict):
        metadata_out = {}
    template_out = _json_obj(registry.get("template_json"), {}) if registry else {}
    if not isinstance(template_out, dict):
        template_out = {}
    if not template_out:
        template_name = ""
        if meta_row and meta_row.get("background_story"):
            template_name = str(meta_row["background_story"]).split("\n")[0].strip()[:60]
        template_out = {
            "template_id": scenario_id,
            "version": None,
            "name": template_name or scenario_id,
            "description": "",
        }
    template_out = dict(template_out)
    template_out.setdefault("template_id", registry.get("template_id") if registry else scenario_id)
    template_out["template_id"] = template_out["template_id"] or scenario_id
    if registry and registry.get("template_version") is not None:
        template_out["version"] = registry.get("template_version")
    elif "version" not in template_out:
        template_out["version"] = None
    template_out.setdefault("name", "")
    template_out.setdefault("description", "")

    package: Dict[str, Any] = {
        "format": "ifrontier.world_package",
        "format_version": 2,
        "package_id": f"pkg-{scenario_id}",
        "scenario_id": scenario_id,
        "template": template_out,
        "metadata": metadata_out,
        "background_story": str(meta_row.get("background_story") or "") if meta_row else "",
        "worldview": _json_obj(meta_row.get("worldview_json"), {}) if meta_row else {},
        "news_store_items": store_items_out,
        "cards": cards_out,
        # Flattened convenience view of prewritten variants (also embedded under
        # each card).  On import the embedded copy wins; duplicates are ignored.
        "variants": [v for card in cards_out for v in (card.get("variants") or [])],
        "exported_at": utc_now_iso(),
    }
    if not isinstance(package["worldview"], dict):
        package["worldview"] = {}
    extensions = _json_obj(registry.get("extension_json"), {}) if registry else {}
    if isinstance(extensions, dict):
        for key, value in extensions.items():
            if key not in package:
                package[key] = reverse_remap_references(value, card_rev)
    return package


def export_scenario_package(scenario_id: str, *, conn: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
    """Export one authoring scenario as a portable v2 world package."""

    with _global_connection(conn) as c:
        return _export_scenario_package(c, scenario_id)


def get_scenario_materialization_inputs(
    scenario_id: str, *, conn: Optional[sqlite3.Connection] = None
) -> Dict[str, Any]:
    """Return export package plus local->instance maps for room snapshots.

    Imported scenarios have explicit mapping rows; directly authored cards were
    never remapped, so their local id equals the stored instance id.  The room
    snapshot must preserve those instance ids (legacy rooms/tests rely on it).
    """

    with _global_connection(conn) as c:
        package = _export_scenario_package(c, scenario_id)
        card_rev, variant_rev, rows = _scenario_reverse_maps(c, scenario_id)
        card_local_to_instance = {r["local_id"]: r["instance_id"] for r in rows if r["entity_kind"] == "card"}
        variant_local_to_instance = {r["local_id"]: r["instance_id"] for r in rows if r["entity_kind"] == "variant"}
        card_map: Dict[str, str] = {}
        for card in package.get("cards") or []:
            local = card["local_id"]
            card_map[local] = card_local_to_instance.get(local, local)
        variant_map: Dict[str, str] = {}
        for card in package.get("cards") or []:
            for variant in card.get("variants") or []:
                local = variant["local_id"]
                variant_map[local] = variant_local_to_instance.get(local, local)
        return {
            "package": package,
            "card_instance_map": card_map,
            "variant_instance_map": variant_map,
        }


# ---------------------------------------------------------------------------
# Scenario import
# ---------------------------------------------------------------------------


def _scenario_state(c: sqlite3.Connection, scenario_id: str) -> Dict[str, Any]:
    registry = _row_to_dict(
        c.execute(
            "SELECT * FROM world_scenario_templates WHERE scenario_id = ? LIMIT 1",
            (scenario_id,),
        ).fetchone()
    )
    main_row = c.execute(
        "SELECT COUNT(*) AS cnt FROM news WHERE scenario_id = ? AND variant_id IS NULL",
        (scenario_id,),
    ).fetchone()
    variant_row = c.execute(
        "SELECT COUNT(*) AS cnt FROM news WHERE scenario_id = ? AND variant_id IS NOT NULL",
        (scenario_id,),
    ).fetchone()
    meta_row = _read_scenario_meta_row(c, scenario_id)
    return {
        "registry": registry,
        "main_count": int(main_row["cnt"]) if main_row is not None else 0,
        "variant_count": int(variant_row["cnt"]) if variant_row is not None else 0,
        "meta": meta_row,
    }


def _import_report(
    *,
    action: str,
    scenario_id: str,
    package_hash: str,
    normalized: Dict[str, Any],
    card_map: Optional[Dict[str, str]] = None,
    variant_map: Optional[Dict[str, str]] = None,
    warnings: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    total_chain_nodes = sum(
        len(item.get("chain_tree") or [])
        for item in (normalized.get("news_store_items") or [])
        if isinstance(item, dict)
    )
    template = normalized.get("template") or {}
    return {
        "ok": True,
        "action": action,
        "scenario_id": scenario_id,
        "package_hash": package_hash,
        "template_id": template.get("template_id"),
        "template_version": template.get("version"),
        "counts": {
            "cards": len(normalized.get("cards") or []),
            "variants": sum(len(card.get("variants") or []) for card in normalized.get("cards") or []),
            "store_items": len(normalized.get("news_store_items") or []),
            "chain_nodes": total_chain_nodes,
        },
        "mapping": {
            "cards": dict(card_map or {}),
            "variants": dict(variant_map or {}),
        },
        "errors": [],
        "warnings": list(warnings if warnings is not None else normalized.get("warnings") or []),
    }


def import_scenario_package(
    scenario_id: str,
    package: Any,
    *,
    actor_id: str = "author",
    on_conflict: str = "replace",
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """Import one world package into an authoring scenario atomically.

    * Validation runs to completion before any write; a bad package writes
      nothing.
    * The same content imported twice into the same scenario is an idempotent
      ``unchanged`` no-op; different content explicitly replaces the scenario.
    * Local ids are remapped to deterministic scenario-scoped instance ids.
    """

    if not isinstance(scenario_id, str) or not scenario_id.strip():
        raise ValueError("scenario_id is required")
    scenario_id = scenario_id.strip()
    on_conflict = str(on_conflict or "replace").strip().lower()
    if on_conflict not in {"replace", "skip", "error", "reject"}:
        raise ValueError("on_conflict must be replace, skip or error")
    normalized = normalize_world_package(package)
    content_hash = package_content_hash(normalized)
    template = dict(normalized.get("template") or {})
    if not template.get("template_id"):
        template["template_id"] = scenario_id
    normalized["template"] = template
    cards = normalized.get("cards") or []
    all_variants = [v for card in cards for v in (card.get("variants") or [])]
    total_variants = len(all_variants)
    deterministic_card_map = {card["local_id"]: card_instance_id(scenario_id, card["local_id"]) for card in cards}
    deterministic_variant_map = {
        variant["local_id"]: variant_instance_id(scenario_id, variant["local_id"])
        for variant in all_variants
    }

    with _global_connection(conn) as c:
        state = _scenario_state(c, scenario_id)
        has_content = bool(
            state["registry"]
            or state["main_count"]
            or state["variant_count"]
            or state["meta"] is not None
        )
        same_content = (
            bool(state["registry"])
            and state["registry"].get("package_hash") == content_hash
            and state["main_count"] == len(cards)
            and state["variant_count"] == total_variants
            and state["meta"] is not None
        )
        if same_content:
            # Still record a newer template label if only that changed.
            with immediate_transaction(c):
                c.execute(
                    """
                    UPDATE world_scenario_templates
                    SET template_id = ?, template_version = ?, template_json = ?, updated_at = ?
                    WHERE scenario_id = ?
                    """,
                    (
                        template.get("template_id"),
                        template.get("version"),
                        json_dumps(template),
                        utc_now_iso(),
                        scenario_id,
                    ),
                )
            return _import_report(
                action="unchanged",
                scenario_id=scenario_id,
                package_hash=content_hash,
                normalized=normalized,
                card_map=deterministic_card_map,
                variant_map=deterministic_variant_map,
            )
        if has_content and on_conflict in {"error", "reject"}:
            raise WorldScenarioConflictError(
                f"scenario {scenario_id!r} already has different content",
                report={
                    "ok": False,
                    "errors": [
                        {
                            "code": "SCENARIO_CONFLICT",
                            "path": "scenario_id",
                            "message": f"scenario {scenario_id!r} already contains different content",
                            "severity": "error",
                        }
                    ],
                    "warnings": [],
                },
            )
        if has_content and on_conflict == "skip":
            return _import_report(
                action="skipped",
                scenario_id=scenario_id,
                package_hash=content_hash,
                normalized=normalized,
                card_map=deterministic_card_map,
                variant_map=deterministic_variant_map,
            )
        action = "replaced" if has_content else "created"

        card_map = deterministic_card_map
        variant_map = deterministic_variant_map
        materialized = materialize_world_package(
            normalized,
            scope_id=scenario_id,
            resolve_time=False,
            card_instance_map=card_map,
            variant_instance_map=variant_map,
        )
        now = utc_now_iso()
        existing_created_at = state["meta"].get("created_at") if state["meta"] else None
        created_at = existing_created_at or now

        with immediate_transaction(c):
            c.execute("DELETE FROM news WHERE scenario_id = ?", (scenario_id,))
            c.execute("DELETE FROM news_scenario_meta WHERE scenario_id = ?", (scenario_id,))
            c.execute("DELETE FROM world_scenario_ref_map WHERE scenario_id = ?", (scenario_id,))
            c.execute("DELETE FROM world_scenario_card_schedules WHERE scenario_id = ?", (scenario_id,))
            c.execute("DELETE FROM world_scenario_metadata WHERE scenario_id = ?", (scenario_id,))
            c.execute("DELETE FROM world_scenario_templates WHERE scenario_id = ?", (scenario_id,))

            c.execute(
                """
                INSERT INTO news_scenario_meta (
                    scenario_id, background_story, worldview_json, news_store_items_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    scenario_id,
                    normalized.get("background_story") or "",
                    json_dumps(normalized.get("worldview") or {}),
                    json_dumps(materialized.get("store_items") or []),
                    created_at,
                    now,
                ),
            )

            for card in materialized["cards"]:
                _insert_news(
                    c,
                    {
                        "card_id": card["card_id"],
                        "variant_id": None,
                        "kind": card["kind"],
                        "text": card.get("text"),
                        "symbols_json": card.get("symbols") or [],
                        "tags_json": card.get("tags") or [],
                        "publisher_id": card.get("publisher_id"),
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
                        "author_id": card.get("author_id"),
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
                    },
                )

            for variant in materialized["variants"]:
                _insert_news(
                    c,
                    {
                        "card_id": variant["card_id"],
                        "variant_id": variant["variant_id"],
                        "kind": variant.get("kind") or "RUMOR",
                        "text": variant.get("text") or "",
                        "symbols_json": variant.get("symbols") or [],
                        "tags_json": variant.get("tags") or [],
                        "publisher_id": variant.get("publisher_id"),
                        "published_at": None,
                        "is_suppressed": 0,
                        "suppression_reason": None,
                        "truth_payload_json": variant.get("truth_payload") or {},
                        "image_uri": variant.get("image_uri"),
                        "image_anchor_id": variant.get("image_anchor_id"),
                        "preset_id": variant.get("preset_id"),
                        "rarity": variant.get("rarity") or "COMMON",
                        "faction": variant.get("faction"),
                        "created_at": now,
                        "author_id": variant.get("author_id"),
                        "parent_variant_id": variant.get("parent_variant_id"),
                        "mutation_depth": int(variant.get("mutation_depth") or 0),
                        "influence_cost": float(variant.get("influence_cost") or 0.0),
                        "risk_roll_json": variant.get("risk_roll") or {},
                        "parent_card_id": None,
                        "activation_prob": 1.0,
                        "scheduled_at": None,
                        "success_criteria_json": {},
                        "failure_outcome_json": {},
                        "scenario_id": scenario_id,
                        "activated_at": None,
                        "scenario_outcome": None,
                    },
                )

            for ref in materialized["ref_map"]:
                c.execute(
                    """
                    INSERT INTO world_scenario_ref_map (
                        scenario_id, entity_kind, scope, local_id, instance_id, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, '{}')
                    """,
                    (
                        scenario_id,
                        ref["entity_kind"],
                        ref.get("scope") or "",
                        ref["local_id"],
                        ref["instance_id"],
                    ),
                )

            for sched in materialized["schedules"]:
                c.execute(
                    """
                    INSERT INTO world_scenario_card_schedules (
                        scenario_id, card_id, schedule_json, preview_scheduled_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        scenario_id,
                        sched["card_id"],
                        json_dumps(sched.get("schedule")),
                        sched.get("preview_scheduled_at"),
                    ),
                )

            metadata = normalized.get("metadata") or {}
            if isinstance(metadata, dict) and metadata:
                c.execute(
                    "INSERT OR REPLACE INTO world_scenario_metadata (scenario_id, entity_kind, entity_id, metadata_json) VALUES (?, 'scenario', ?, ?)",
                    (scenario_id, scenario_id, json_dumps(metadata)),
                )
            for card in materialized["cards"]:
                if card.get("metadata"):
                    c.execute(
                        "INSERT OR REPLACE INTO world_scenario_metadata (scenario_id, entity_kind, entity_id, metadata_json) VALUES (?, 'card', ?, ?)",
                        (scenario_id, card["card_id"], json_dumps(card["metadata"])),
                    )
                if card.get("extensions"):
                    c.execute(
                        "INSERT OR REPLACE INTO world_scenario_metadata (scenario_id, entity_kind, entity_id, metadata_json) VALUES (?, 'card_extension', ?, ?)",
                        (scenario_id, card["card_id"], json_dumps(card["extensions"])),
                    )
            for variant in materialized["variants"]:
                if variant.get("metadata"):
                    c.execute(
                        "INSERT OR REPLACE INTO world_scenario_metadata (scenario_id, entity_kind, entity_id, metadata_json) VALUES (?, 'variant', ?, ?)",
                        (scenario_id, variant["variant_id"], json_dumps(variant["metadata"])),
                    )
                if variant.get("extensions"):
                    c.execute(
                        "INSERT OR REPLACE INTO world_scenario_metadata (scenario_id, entity_kind, entity_id, metadata_json) VALUES (?, 'variant_extension', ?, ?)",
                        (scenario_id, variant["variant_id"], json_dumps(variant["extensions"])),
                    )

            template_out = dict(normalized.get("template") or {})
            template_out["template_id"] = template_out.get("template_id") or scenario_id
            c.execute(
                """
                INSERT INTO world_scenario_templates (
                    scenario_id, template_id, template_version, template_json, package_hash,
                    export_format_version, metadata_json, extension_json, source, actor_id,
                    imported_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 2, ?, ?, 'import', ?, ?, ?)
                """,
                (
                    scenario_id,
                    template_out.get("template_id"),
                    template_out.get("version"),
                    json_dumps(template_out),
                    content_hash,
                    json_dumps(normalized.get("metadata") or {}),
                    json_dumps(normalized.get("extensions") or {}),
                    actor_id,
                    now,
                    now,
                ),
            )

        return _import_report(
            action=action,
            scenario_id=scenario_id,
            package_hash=content_hash,
            normalized=normalized,
            card_map=card_map,
            variant_map=variant_map,
        )


def update_scenario_metadata(
    scenario_id: str,
    *,
    metadata: Optional[Dict[str, Any]] = None,
    extensions: Optional[Dict[str, Any]] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """Persist arbitrary scenario metadata/top-level extensions (round-trip)."""

    with _global_connection(conn) as c:
        now = utc_now_iso()
        with immediate_transaction(c):
            if metadata is not None:
                c.execute(
                    "INSERT OR REPLACE INTO world_scenario_metadata (scenario_id, entity_kind, entity_id, metadata_json) VALUES (?, 'scenario', ?, ?)",
                    (scenario_id, scenario_id, json_dumps(metadata or {})),
                )
            if extensions is not None:
                row = c.execute(
                    "SELECT 1 FROM world_scenario_templates WHERE scenario_id = ? LIMIT 1",
                    (scenario_id,),
                ).fetchone()
                if row is None:
                    c.execute(
                        """
                        INSERT INTO world_scenario_templates (
                            scenario_id, template_id, template_version, template_json, package_hash,
                            export_format_version, metadata_json, extension_json, source, actor_id,
                            imported_at, updated_at
                        ) VALUES (?, ?, NULL, '{}', '', 2, ?, ?, 'manual', 'author', ?, ?)
                        """,
                        (scenario_id, scenario_id, json_dumps(metadata or {}), json_dumps(extensions or {}), now, now),
                    )
                else:
                    c.execute(
                        "UPDATE world_scenario_templates SET extension_json = ?, updated_at = ? WHERE scenario_id = ?",
                        (json_dumps(extensions or {}), now, scenario_id),
                    )
        return {"ok": True, "scenario_id": scenario_id}


from ifrontier.services.world_template_templates import (  # noqa: E402,F401
    export_template_package,
    get_template,
    import_template_package,
    list_template_versions,
    list_templates,
    publish_template_version,
    save_template_draft,
)


__all__ = [
    "delete_scenario",
    "export_scenario_package",
    "export_template_package",
    "get_scenario_meta",
    "get_scenario_materialization_inputs",
    "get_template",
    "import_scenario_package",
    "import_template_package",
    "list_template_versions",
    "list_templates",
    "publish_template_version",
    "save_template_draft",
    "update_scenario_metadata",
]
