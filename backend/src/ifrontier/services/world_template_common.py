"""Shared constants, errors, time/schedule parsing, reference remapping and
instance materialization for the world-template package format.

Kept separate from :mod:`ifrontier.services.world_template_package` so the
validation rules and the id/allocation helpers stay reviewable and under the
1200-line file budget.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from uuid import NAMESPACE_URL, UUID, uuid5


WORLD_PACKAGE_FORMAT = "ifrontier.world_package"
WORLD_PACKAGE_FORMAT_VERSION = 2
SUPPORTED_FORMAT_VERSIONS = (1, 2)

#: Canonical preview base for relative schedules in the authoring database.
#: It is *not* used for runtime scheduling; rooms resolve from their own
#: opening time base.  It only keeps Studio's graph layout deterministic.
PREVIEW_TIME_BASE = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

#: Bounds checked before any write.  Exceeding any of these rejects the whole
#: package (no partial import).
MAX_PACKAGE_BYTES = 5 * 1024 * 1024
MAX_CARDS = 500
MAX_VARIANTS_TOTAL = 1000
MAX_VARIANTS_PER_CARD = 100
MAX_STORE_ITEMS = 200
MAX_CHAIN_NODES_PER_ITEM = 200
MAX_CHAIN_NODES_TOTAL = 1000
MAX_PARENT_DEPTH = 64
MAX_VARIANT_DEPTH = 32
MAX_OFFSET_SECONDS = 10 * 365 * 24 * 3600
MIN_ABSOLUTE_YEAR = 1970
MAX_ABSOLUTE_YEAR = 2200

_PACKAGE_NAMESPACE = uuid5(NAMESPACE_URL, "https://ifrontier.local/world-template")

_RELATIVE_MODES = {"relative", "after_start", "relative_to_start", "after-start", "rel"}
_ABSOLUTE_MODES = {"absolute", "fixed", "fixed_date", "calendar", "at"}

_RELATIVE_KEYS: Dict[str, int] = {
    "offset_seconds": 1,
    "after_start_seconds": 1,
    "relative_offset_seconds": 1,
    "delay_seconds": 1,
    "seconds": 1,
    "offset_minutes": 60,
    "after_start_minutes": 60,
    "minutes": 60,
    "offset_hours": 3600,
    "after_start_hours": 3600,
    "hours": 3600,
    "offset_days": 86400,
    "after_start_days": 86400,
    "days": 86400,
    "after_start": 1,
}

_ABSOLUTE_KEYS = ("at", "absolute", "datetime", "date", "iso", "scheduled_at")


_WORLD_FACT_CONDITION_STATES = {
    "OCCURRED",
    "UNDISCLOSED",
    "PUBLISHED",
    "CANDIDATE",
    "RETRACTED",
    "ABSENT",
}
_COMPANY_STATES = {
    "OPERATING",
    "DISTRESSED",
    "DEFAULTED",
    "RESTRUCTURING",
    "LIQUIDATING",
    "EXITED",
}

#: Keys whose values are local card references and must be remapped together.
_REF_KEY_EXACT = {
    "requires_broadcast_card",
    "excludes_broadcast_card",
    "card_local_id",
    "card_local_ids",
    "card_ref",
    "card_refs",
    "source_card_local_id",
    "target_card_local_id",
    "parent_card_local_id",
}
_COMPANION_REF_KEYS = {
    "source_card_local_id",
    "target_card_local_id",
    "card_local_id",
    "parent_card_local_id",
}



class WorldTemplateError(ValueError):
    """Base error with a machine-readable report."""

    def __init__(self, message: str, *, report: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.report = report or {"ok": False, "errors": [], "warnings": []}
        self.errors = list(self.report.get("errors") or [])
        self.warnings = list(self.report.get("warnings") or [])


class WorldPackageError(WorldTemplateError):
    """Package failed validation; nothing was written."""


class WorldTemplateNotFoundError(WorldTemplateError):
    def __init__(self, message: str):
        super().__init__(message, report={"ok": False, "errors": [error("NOT_FOUND", "", message)], "warnings": []})


class WorldScenarioConflictError(WorldTemplateError):
    """Scenario already contains different content and on_conflict='error'."""


def error(code: str, path: str, message: str) -> Dict[str, str]:
    return {"code": str(code), "path": str(path), "message": str(message), "severity": "error"}


def warning(code: str, path: str, message: str) -> Dict[str, str]:
    return {"code": str(code), "path": str(path), "message": str(message), "severity": "warning"}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _deepcopy(value: Any) -> Any:
    return copy.deepcopy(value)


deep_copy = _deepcopy


def parse_iso_utc(value: Any, *, name: str = "timestamp") -> datetime:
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


def _validate_absolute_time(value: Any, path: str, errors: List[Dict[str, str]]) -> Optional[str]:
    try:
        dt = parse_iso_utc(value, name="scheduled_at")
    except ValueError:
        errors.append(error("INVALID_SCHEDULE_TIME", path, "schedule time must be an ISO-8601 timestamp"))
        return None
    if not (MIN_ABSOLUTE_YEAR <= dt.year <= MAX_ABSOLUTE_YEAR):
        errors.append(error("SCHEDULE_TIME_OUT_OF_RANGE", path, f"calendar time must be between {MIN_ABSOLUTE_YEAR} and {MAX_ABSOLUTE_YEAR}"))
        return None
    return dt.isoformat()


def _offset_from_mapping(mapping: Dict[str, Any]) -> Tuple[Optional[int], int]:
    """Return (offset_seconds, number_of_keys_used) from a schedule mapping."""

    total = 0.0
    used = 0
    for key, multiplier in _RELATIVE_KEYS.items():
        if key not in mapping:
            continue
        raw = mapping.get(key)
        if raw is None:
            continue
        if not _is_number(raw):
            return None, used
        total += float(raw) * multiplier
        used += 1
    if "value" in mapping and "unit" in mapping:
        value = mapping.get("value")
        unit = str(mapping.get("unit") or "").strip().lower()
        if not _is_number(value):
            return None, used
        unit_seconds = {
            "s": 1,
            "sec": 1,
            "second": 1,
            "seconds": 1,
            "m": 60,
            "min": 60,
            "minute": 60,
            "minutes": 60,
            "h": 3600,
            "hour": 3600,
            "hours": 3600,
            "d": 86400,
            "day": 86400,
            "days": 86400,
        }.get(unit)
        if unit_seconds is None:
            return None, used
        total += float(value) * unit_seconds
        used += 1
    return int(round(total)), used


def normalize_schedule(card: Dict[str, Any], path: str, errors: List[Dict[str, str]]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Normalize a card's schedule into canonical form.

    Returns ``(schedule, preview_scheduled_at)``.  ``schedule`` is either
    ``{"mode": "relative", "offset_seconds": int}`` or
    ``{"mode": "absolute", "at": iso}``.
    """

    raw_schedule = card.get("schedule")
    preview_raw = card.get("scheduled_at")
    relative: Optional[int] = None
    absolute: Optional[str] = None

    if raw_schedule is not None:
        if not isinstance(raw_schedule, dict):
            errors.append(error("INVALID_SCHEDULE", f"{path}.schedule", "schedule must be an object"))
            return None, None
        mode_raw = str(raw_schedule.get("mode") or raw_schedule.get("type") or "").strip().lower()
        offset, used = _offset_from_mapping(raw_schedule)
        at_key = next((k for k in _ABSOLUTE_KEYS if k in raw_schedule and raw_schedule.get(k) not in (None, "")), None)
        is_relative = mode_raw in _RELATIVE_MODES or (mode_raw == "" and used > 0)
        is_absolute = mode_raw in _ABSOLUTE_MODES or (mode_raw == "" and at_key is not None)
        if is_relative and is_absolute:
            errors.append(error("AMBIGUOUS_SCHEDULE", f"{path}.schedule", "schedule cannot be both relative and absolute"))
            return None, None
        if is_relative:
            if used <= 0 or offset is None:
                errors.append(error("INVALID_SCHEDULE", f"{path}.schedule", "relative schedule needs a numeric offset"))
                return None, None
            if offset < 0 or offset > MAX_OFFSET_SECONDS:
                errors.append(error("SCHEDULE_OFFSET_OUT_OF_RANGE", f"{path}.schedule", f"offset_seconds must be within 0..{MAX_OFFSET_SECONDS}"))
                return None, None
            relative = offset
        elif is_absolute:
            if at_key is None:
                errors.append(error("INVALID_SCHEDULE", f"{path}.schedule", "absolute schedule needs an ISO timestamp in 'at'"))
                return None, None
            absolute = _validate_absolute_time(raw_schedule.get(at_key), f"{path}.schedule.{at_key}", errors)
        else:
            errors.append(error("INVALID_SCHEDULE", f"{path}.schedule", "schedule mode must be relative or absolute"))
            return None, None
    else:
        offset, used = _offset_from_mapping(card)
        if used > 0:
            if offset is None or offset < 0 or offset > MAX_OFFSET_SECONDS:
                errors.append(error("SCHEDULE_OFFSET_OUT_OF_RANGE", f"{path}.schedule", f"offset_seconds must be within 0..{MAX_OFFSET_SECONDS}"))
                return None, None
            relative = offset
        elif preview_raw not in (None, ""):
            absolute = _validate_absolute_time(preview_raw, f"{path}.scheduled_at", errors)
            if absolute is None:
                return None, None

    preview: Optional[str] = None
    if preview_raw not in (None, ""):
        try:
            preview_dt = parse_iso_utc(preview_raw, name="scheduled_at")
            if MIN_ABSOLUTE_YEAR <= preview_dt.year <= MAX_ABSOLUTE_YEAR:
                preview = preview_dt.isoformat()
        except ValueError:
            errors.append(error("INVALID_SCHEDULE_TIME", f"{path}.scheduled_at", "scheduled_at must be an ISO-8601 timestamp"))
            return None, None

    if relative is not None:
        if preview is None:
            preview = (PREVIEW_TIME_BASE + timedelta(seconds=relative)).isoformat()
        return {"mode": "relative", "offset_seconds": relative}, preview
    if absolute is not None:
        return {"mode": "absolute", "at": absolute}, absolute
    return None, preview



def _chain_prefix(scope_id: str) -> str:
    digest = hashlib.sha1(str(scope_id).encode("utf-8")).hexdigest()[:10]
    return f"wt-{digest}-s"


def chain_node_instance_id(scope_id: str, store_index: int, local_node_id: str) -> str:
    return f"{_chain_prefix(scope_id)}{int(store_index)}__{local_node_id}"


def strip_chain_node_instance_id(scope_id: str, store_index: int, instance_id: str) -> str:
    prefix = f"{_chain_prefix(scope_id)}{int(store_index)}__"
    return instance_id[len(prefix):] if instance_id.startswith(prefix) else instance_id


def card_instance_id(scope_id: str, local_id: str) -> str:
    return str(uuid5(_PACKAGE_NAMESPACE, f"{scope_id}:card:{local_id}"))


def variant_instance_id(scope_id: str, local_id: str) -> str:
    return str(uuid5(_PACKAGE_NAMESPACE, f"{scope_id}:variant:{local_id}"))


def _ref_key_matches(key: str) -> bool:
    if key in _REF_KEY_EXACT:
        return True
    return key.endswith(("_card_local_id", "_card_local_ids", "_card_ref", "_card_refs"))


def _ref_value_strings(value: Any) -> List[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str)]
    return []


def _path_is_world_action(path: str) -> bool:
    """True for the dictionary path of a ``world_action`` mapping."""

    tail = str(path or "").rsplit(".", 1)[-1]
    return tail == "world_action"


def looks_like_room_known_card_ref(value: str) -> bool:
    """Whether a raw external/room-known card id is clearly namespace-qualified.

    Package-local card ids win the mapping lookup first.  A bare identifier
    which is not a local card and is not prefixed with ``external:`` is
    treated as a dangling local reference; namespaced ids (``scn:war:1``) and
    UUID instance ids remain accepted for compatibility with existing rooms.
    """

    raw = str(value or "").strip()
    if not raw:
        return False
    if raw.startswith("external:") or ":" in raw:
        return True
    try:
        UUID(raw)
        return True
    except ValueError:
        return False


def _map_world_action_card_ref(
    value: str,
    card_map: Dict[str, str],
    *,
    errors: Optional[List[Dict[str, str]]] = None,
    path: str = "",
) -> str:
    """Remap ``world_action.card_id``: local id -> instance, external -> raw id.

    Unlike generic ``*_card_local_id`` keys, ``world_action.card_id`` has a
    long-standing meaning as a runtime/room-known id.  Local package ids win;
    ``external:<id>`` becomes the raw id; qualified room-known ids pass through
    unchanged for backward compatibility.
    """

    if value in card_map:
        return card_map[value]
    if value.startswith("external:"):
        return value[len("external:") :]
    if errors is not None and not looks_like_room_known_card_ref(value):
        errors.append(
            error(
                "DANGLING_CARD_REFERENCE",
                path,
                f"world_action.card_id references unknown card local id {value!r}; "
                "use external:<id> for an external/room-known card",
            )
        )
    return value


def _reverse_world_action_card_ref(value: str, reverse_card_map: Dict[str, str]) -> str:
    """Reverse-map a runtime ``world_action.card_id`` without breaking externals."""

    if value in reverse_card_map:
        return reverse_card_map[value]
    if value.startswith("external:"):
        return value
    if looks_like_room_known_card_ref(value):
        # Namespaced and UUID room-known ids keep their raw form (old packages
        # such as ``scn:war:1`` round-trip unchanged).
        return value
    # A bare unknown runtime id is an external ref; make the export explicit so
    # a later import does not treat it as a dangling package-local id.
    return "external:" + value


def iter_reference_entries(obj: Any, path: str = ""):
    """Yield ``(path, key, value, owning_dict)`` for card-reference keys."""

    if isinstance(obj, dict):
        for key, value in list(obj.items()):
            child_path = f"{path}.{key}" if path else str(key)
            if _ref_key_matches(str(key)) and isinstance(value, (str, list, tuple)):
                yield child_path, str(key), value, obj
            if isinstance(value, (dict, list)):
                yield from iter_reference_entries(value, child_path)
    elif isinstance(obj, list):
        for index, item in enumerate(obj):
            if isinstance(item, (dict, list)):
                yield from iter_reference_entries(item, f"{path}[{index}]")


def _map_ref_value(
    value: str,
    card_map: Dict[str, str],
    *,
    external_prefix: bool,
    errors: Optional[List[Dict[str, str]]] = None,
    path: str = "",
) -> str:
    if value in card_map:
        return card_map[value]
    if value.startswith("external:"):
        return value[len("external:") :]
    if external_prefix:
        return "external:" + value
    if errors is not None:
        errors.append(error("DANGLING_CARD_REFERENCE", path, f"card reference {value!r} does not exist in package"))
    return value


def remap_references(
    obj: Any,
    card_map: Dict[str, str],
    *,
    external_prefix: bool = True,
    errors: Optional[List[Dict[str, str]]] = None,
    path: str = "",
    add_companion: bool = True,
) -> Any:
    """Recursively remap local card references inside ``obj``.

    When ``errors`` is given the function validates instead of silently
    leaving unknown references untouched.  Companion ``card_id`` fields next
    to a ``*_card_local_id`` reference are updated to the mapped instance id
    so runtime readers can use either key.
    """

    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        mapped_primary: List[str] = []
        companion_primary: Optional[str] = None
        world_action_context = _path_is_world_action(path)
        for key, value in obj.items():
            key_str = str(key)
            if world_action_context and key_str == "card_id" and isinstance(value, str):
                out[key] = _map_world_action_card_ref(
                    value,
                    card_map,
                    errors=errors,
                    path=f"{path}.{key_str}" if path else key_str,
                )
                continue
            if _ref_key_matches(key_str) and isinstance(value, (str, list, tuple)):
                if isinstance(value, str):
                    mapped = _map_ref_value(value, card_map, external_prefix=external_prefix, errors=errors, path=f"{path}.{key_str}" if path else key_str)
                    out[key] = mapped
                    mapped_primary.append(mapped)
                    if (
                        (key_str in _COMPANION_REF_KEYS or key_str.endswith("_card_local_id"))
                        and companion_primary is None
                    ):
                        companion_primary = mapped
                else:
                    out[key] = [
                        _map_ref_value(item, card_map, external_prefix=external_prefix, errors=errors, path=f"{path}.{key_str}[{idx}]" if path else f"{key_str}[{idx}]")
                        if isinstance(item, str)
                        else remap_references(item, card_map, external_prefix=external_prefix, errors=errors, path=f"{path}.{key_str}[{idx}]" if path else f"{key_str}[{idx}]", add_companion=add_companion)
                        for idx, item in enumerate(value)
                    ]
            else:
                out[key] = remap_references(value, card_map, external_prefix=external_prefix, errors=errors, path=f"{path}.{key_str}" if path else key_str, add_companion=add_companion)

        # Companion card_id updates: runtime plot/delivery readers may use
        # either ``*_local_id`` or ``card_id``; both point at the instance id.
        if "card_id" in obj and isinstance(obj.get("card_id"), str):
            raw_card_id = obj.get("card_id")
            companion_found = any(
                _ref_key_matches(k) and k in _COMPANION_REF_KEYS or (
                    _ref_key_matches(k) and k.endswith("_card_local_id")
                )
                for k in obj.keys()
            )
            if companion_found:
                if raw_card_id in card_map:
                    out["card_id"] = card_map[raw_card_id]
                elif raw_card_id.startswith("external:"):
                    out["card_id"] = raw_card_id[len("external:") :]
                elif mapped_primary:
                    out["card_id"] = mapped_primary[0]
        elif companion_primary is not None and add_companion:
            out["card_id"] = companion_primary
        return out
    if isinstance(obj, list):
        return [
            remap_references(
                item,
                card_map,
                external_prefix=external_prefix,
                errors=errors,
                path=f"{path}[{idx}]" if path else f"[{idx}]",
                add_companion=add_companion,
            )
            for idx, item in enumerate(obj)
        ]
    return obj


def reverse_remap_references(
    obj: Any,
    reverse_card_map: Dict[str, str],
    *,
    add_external_prefix_for_unknown: bool = True,
    path: str = "",
) -> Any:
    """Map runtime instance card ids back to package-local ids for export."""

    def _reverse_value(value: str) -> str:
        if value in reverse_card_map:
            return reverse_card_map[value]
        if value.startswith("external:"):
            return value
        if add_external_prefix_for_unknown:
            return "external:" + value
        return value

    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        has_ref_key = False
        world_action_context = _path_is_world_action(path)
        for key, value in obj.items():
            key_str = str(key)
            if world_action_context and key_str == "card_id" and isinstance(value, str):
                out[key] = _reverse_world_action_card_ref(value, reverse_card_map)
                continue
            if _ref_key_matches(key_str) and isinstance(value, (str, list, tuple)):
                has_ref_key = True
                if isinstance(value, str):
                    out[key] = _reverse_value(value)
                else:
                    out[key] = [
                        _reverse_value(item)
                        if isinstance(item, str)
                        else reverse_remap_references(
                            item,
                            reverse_card_map,
                            add_external_prefix_for_unknown=add_external_prefix_for_unknown,
                            path=f"{path}.{key_str}[{idx}]" if path else f"{key_str}[{idx}]",
                        )
                        for idx, item in enumerate(value)
                    ]
            else:
                out[key] = reverse_remap_references(
                    value,
                    reverse_card_map,
                    add_external_prefix_for_unknown=add_external_prefix_for_unknown,
                    path=f"{path}.{key_str}" if path else key_str,
                )
        if has_ref_key and "card_id" in obj and isinstance(obj.get("card_id"), str):
            raw_card_id = obj.get("card_id")
            if raw_card_id in reverse_card_map:
                out["card_id"] = reverse_card_map[raw_card_id]
            elif raw_card_id.startswith("external:"):
                out["card_id"] = raw_card_id
        return out
    if isinstance(obj, list):
        return [
            reverse_remap_references(
                item,
                reverse_card_map,
                add_external_prefix_for_unknown=add_external_prefix_for_unknown,
                path=f"{path}[{idx}]" if path else f"[{idx}]",
            )
            for idx, item in enumerate(obj)
        ]
    return obj



def package_content_hash(normalized: Dict[str, Any]) -> str:
    """Stable hash of the semantic package content (timestamps/scope excluded)."""

    semantic = {
        "metadata": normalized.get("metadata") or {},
        "extensions": normalized.get("extensions") or {},
        "background_story": normalized.get("background_story") or "",
        "worldview": normalized.get("worldview") or {},
        "news_store_items": normalized.get("news_store_items") or [],
        "cards": normalized.get("cards") or [],
    }
    blob = json.dumps(semantic, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def resolve_schedule_for_time_base(schedule: Optional[Dict[str, Any]], time_base: Optional[Dict[str, Any]]) -> Optional[str]:
    """Resolve a card schedule once against a room's opening time base."""

    if not schedule:
        return None
    mode = str(schedule.get("mode") or "").strip().lower()
    if mode == "absolute":
        return parse_iso_utc(schedule.get("at"), name="schedule.at").isoformat()
    if mode == "relative":
        if not time_base or not time_base.get("logical_start_utc"):
            raise ValueError("relative schedule requires time_base.logical_start_utc")
        start = parse_iso_utc(time_base["logical_start_utc"], name="time_base.logical_start_utc")
        offset = int(schedule.get("offset_seconds", 0))
        return (start + timedelta(seconds=offset)).isoformat()
    raise ValueError(f"unknown schedule mode {mode!r}")


def materialize_world_package(
    normalized: Dict[str, Any],
    *,
    scope_id: str,
    time_base: Optional[Dict[str, Any]] = None,
    resolve_time: bool = False,
    card_instance_map: Optional[Dict[str, str]] = None,
    variant_instance_map: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Allocate runtime ids for one package instance and remap every reference.

    ``scope_id`` is the scenario id (for authoring imports) or the room id (for
    packages attached directly to a room).  Deterministic UUIDv5 ids make
    repeated imports into the same scenario, and room restarts, idempotent.
    """

    card_map: Dict[str, str] = {}
    for card in normalized.get("cards") or []:
        local = card["local_id"]
        if card_instance_map and local in card_instance_map:
            card_map[local] = str(card_instance_map[local])
        else:
            card_map[local] = card_instance_id(scope_id, local)
    variant_map: Dict[str, str] = {}
    for card in normalized.get("cards") or []:
        for variant in card.get("variants") or []:
            local = variant["local_id"]
            if variant_instance_map and local in variant_instance_map:
                variant_map[local] = str(variant_instance_map[local])
            else:
                variant_map[local] = variant_instance_id(scope_id, local)

    if resolve_time and time_base is None:
        raise ValueError("resolve_time requires time_base")

    # Store items and chain-tree node remapping.
    materialized_store_items: List[Dict[str, Any]] = []
    for store_index, item in enumerate(normalized.get("news_store_items") or []):
        item_out = remap_references(_deepcopy(item), card_map, external_prefix=False)
        node_map: Dict[str, str] = {}
        for node in item_out.get("chain_tree") or []:
            local_node = node.get("node_id")
            if isinstance(local_node, str):
                node_map[local_node] = chain_node_instance_id(scope_id, store_index, local_node)
        for node in item_out.get("chain_tree") or []:
            local_node = node.get("node_id")
            if isinstance(local_node, str) and local_node in node_map:
                node["node_id"] = node_map[local_node]
            parent = node.get("parent_node_id")
            if isinstance(parent, str) and parent in node_map:
                node["parent_node_id"] = node_map[parent]
        materialized_store_items.append(item_out)

    materialized_cards: List[Dict[str, Any]] = []
    materialized_variants: List[Dict[str, Any]] = []
    ref_map: List[Dict[str, str]] = []
    schedules: List[Dict[str, Any]] = []
    for card in normalized.get("cards") or []:
        local = card["local_id"]
        instance = card_map[local]
        parent_local = card.get("parent_local_id")
        if parent_local and parent_local.startswith("external:"):
            parent_instance = parent_local[len("external:") :]
        else:
            parent_instance = card_map.get(parent_local) if parent_local else None
        schedule = _deepcopy(card.get("schedule"))
        try:
            scheduled_at = resolve_schedule_for_time_base(schedule, time_base) if resolve_time else card.get("preview_scheduled_at")
        except ValueError:
            scheduled_at = card.get("preview_scheduled_at")
        card_out: Dict[str, Any] = {
            "local_id": local,
            "card_id": instance,
            "parent_local_id": parent_local,
            "parent_card_id": parent_instance,
            "kind": card["kind"],
            "text": card.get("text"),
            "symbols": list(card.get("symbols") or []),
            "tags": list(card.get("tags") or []),
            "truth_payload": _deepcopy(card.get("truth_payload") or {}),
            "image_uri": card.get("image_uri"),
            "image_anchor_id": card.get("image_anchor_id"),
            "preset_id": card.get("preset_id"),
            "publisher_id": card.get("publisher_id"),
            "author_id": card.get("author_id"),
            "rarity": card.get("rarity") or "COMMON",
            "faction": card.get("faction"),
            "activation_prob": card.get("activation_prob", 1.0),
            "schedule": schedule,
            "scheduled_at": scheduled_at,
            "preview_scheduled_at": card.get("preview_scheduled_at"),
            "success_criteria": remap_references(_deepcopy(card.get("success_criteria") or {}), card_map, external_prefix=False),
            "failure_outcome": remap_references(_deepcopy(card.get("failure_outcome") or {}), card_map, external_prefix=False),
            "metadata": remap_references(_deepcopy(card.get("metadata") or {}), card_map, external_prefix=False, add_companion=False),
            "extensions": remap_references(_deepcopy(card.get("extensions") or {}), card_map, external_prefix=False, add_companion=False),
            "variants": [],
        }
        for variant in card.get("variants") or []:
            v_local = variant["local_id"]
            v_instance = variant_map.get(v_local) or variant_instance_id(scope_id, v_local)
            parent_v_local = variant.get("parent_variant_local_id")
            if parent_v_local and parent_v_local.startswith("external:"):
                parent_v_instance = parent_v_local[len("external:") :]
            else:
                parent_v_instance = variant_map.get(parent_v_local) if parent_v_local else None
            variant_out = {
                "local_id": v_local,
                "variant_id": v_instance,
                "card_local_id": local,
                "card_id": instance,
                "parent_variant_local_id": parent_v_local,
                "parent_variant_id": parent_v_instance,
                "phase": "prewritten",
                "source": variant.get("source") or "template",
                "kind": variant.get("kind") or card["kind"],
                "text": variant.get("text", ""),
                "author_id": variant.get("author_id"),
                "symbols": list(variant.get("symbols") or []),
                "tags": list(variant.get("tags") or []),
                "truth_payload": _deepcopy(variant.get("truth_payload") or {}),
                "image_uri": variant.get("image_uri"),
                "image_anchor_id": variant.get("image_anchor_id"),
                "preset_id": variant.get("preset_id"),
                "publisher_id": variant.get("publisher_id"),
                "rarity": variant.get("rarity") or "COMMON",
                "faction": variant.get("faction"),
                "mutation_depth": int(variant.get("mutation_depth", 0)),
                "influence_cost": float(variant.get("influence_cost", 0.0)),
                "risk_roll": _deepcopy(variant.get("risk_roll") or {}),
                "metadata": remap_references(_deepcopy(variant.get("metadata") or {}), card_map, external_prefix=False, add_companion=False),
                "extensions": remap_references(_deepcopy(variant.get("extensions") or {}), card_map, external_prefix=False, add_companion=False),
            }
            card_out["variants"].append(variant_out)
            materialized_variants.append(variant_out)
            ref_map.append(
                {
                    "entity_kind": "variant",
                    "scope": local,
                    "local_id": v_local,
                    "instance_id": v_instance,
                }
            )
        ref_map.append({"entity_kind": "card", "scope": "", "local_id": local, "instance_id": instance})
        schedules.append(
            {
                "local_id": local,
                "card_id": instance,
                "schedule": schedule,
                "preview_scheduled_at": card.get("preview_scheduled_at"),
                "scheduled_at": scheduled_at,
            }
        )
        materialized_cards.append(card_out)

    return {
        "scope_id": str(scope_id),
        "time_base": _deepcopy(time_base),
        "resolve_time": bool(resolve_time),
        "template": _deepcopy(normalized.get("template") or {}),
        "package_id": normalized.get("package_id") or "",
        "scenario_id": normalized.get("scenario_id"),
        "metadata": remap_references(_deepcopy(normalized.get("metadata") or {}), card_map, external_prefix=False, add_companion=False),
        "extensions": remap_references(_deepcopy(normalized.get("extensions") or {}), card_map, external_prefix=False, add_companion=False),
        "background_story": normalized.get("background_story") or "",
        "worldview": _deepcopy(normalized.get("worldview") or {}),
        "store_items": materialized_store_items,
        "cards": materialized_cards,
        "variants": materialized_variants,
        "ref_map": ref_map,
        "schedules": schedules,
    }


def semantic_package_view(package: Dict[str, Any]) -> Dict[str, Any]:
    """Strip volatile fields for round-trip comparisons in tests/tools."""

    return {
        "metadata": package.get("metadata") or {},
        "extensions": package.get("extensions") or {},
        "background_story": package.get("background_story") or "",
        "worldview": package.get("worldview") or {},
        "news_store_items": package.get("news_store_items") or [],
        "cards": package.get("cards") or [],
    }

__all__ = [
    "MAX_ABSOLUTE_YEAR",
    "MAX_CHAIN_NODES_PER_ITEM",
    "MAX_CHAIN_NODES_TOTAL",
    "MAX_CARDS",
    "MAX_OFFSET_SECONDS",
    "MAX_PACKAGE_BYTES",
    "MAX_PARENT_DEPTH",
    "MAX_STORE_ITEMS",
    "MAX_VARIANTS_PER_CARD",
    "MAX_VARIANTS_TOTAL",
    "MAX_VARIANT_DEPTH",
    "MIN_ABSOLUTE_YEAR",
    "PREVIEW_TIME_BASE",
    "SUPPORTED_FORMAT_VERSIONS",
    "WORLD_PACKAGE_FORMAT",
    "WORLD_PACKAGE_FORMAT_VERSION",
    "WorldPackageError",
    "WorldScenarioConflictError",
    "WorldTemplateError",
    "WorldTemplateNotFoundError",
    "card_instance_id",
    "chain_node_instance_id",
    "deep_copy",
    "error",
    "iter_reference_entries",
    "materialize_world_package",
    "normalize_schedule",
    "package_content_hash",
    "parse_iso_utc",
    "remap_references",
    "resolve_schedule_for_time_base",
    "reverse_remap_references",
    "semantic_package_view",
    "strip_chain_node_instance_id",
    "variant_instance_id",
    "warning",
]
