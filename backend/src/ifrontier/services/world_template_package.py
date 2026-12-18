"""World-template package format v2: normalization and validation.

The package format is data-only.  A package exported from one scenario uses
**local** identifiers (``local_id`` / ``card_id`` inside the package); importing
it into another scenario allocates fresh instance ids and remaps every internal
reference.  The original v1 package shape (no ``format_version``, only
``cards[].card_id``/``parent_card_id``/``scheduled_at``) is accepted and
upgraded to v2.

Time is authored either relatively (``offset_seconds`` after room start) or as
a fixed calendar instant (legacy ``scheduled_at``).  Time parsing, reference
remapping and instance materialization live in
:mod:`ifrontier.services.world_template_common`; this module owns the
authoring/validation rules and its readable error report.
"""
from __future__ import annotations

import copy
import json
from typing import Any, Dict, List, Optional, Set, Tuple

from ifrontier.services.world_template_common import (  # noqa: F401
    MAX_ABSOLUTE_YEAR,
    MAX_CHAIN_NODES_PER_ITEM,
    MAX_CHAIN_NODES_TOTAL,
    MAX_CARDS,
    MAX_OFFSET_SECONDS,
    MAX_PACKAGE_BYTES,
    MAX_PARENT_DEPTH,
    MAX_STORE_ITEMS,
    MAX_VARIANTS_PER_CARD,
    MAX_VARIANTS_TOTAL,
    MAX_VARIANT_DEPTH,
    MIN_ABSOLUTE_YEAR,
    PREVIEW_TIME_BASE,
    SUPPORTED_FORMAT_VERSIONS,
    WORLD_PACKAGE_FORMAT,
    WORLD_PACKAGE_FORMAT_VERSION,
    WorldPackageError,
    WorldScenarioConflictError,
    WorldTemplateError,
    WorldTemplateNotFoundError,
    _COMPANY_STATES,
    _RELATIVE_KEYS,
    _WORLD_FACT_CONDITION_STATES,
    _deepcopy,
    _is_number,
    _ref_value_strings,
    card_instance_id,
    chain_node_instance_id,
    error,
    iter_reference_entries,
    looks_like_room_known_card_ref,
    materialize_world_package,
    normalize_schedule,
    package_content_hash,
    parse_iso_utc,
    remap_references,
    resolve_schedule_for_time_base,
    reverse_remap_references,
    semantic_package_view,
    strip_chain_node_instance_id,
    warning,
    variant_instance_id,
)
_CARD_KNOWN_KEYS = {
    "local_id",
    "card_id",
    "id",
    "kind",
    "text",
    "symbols",
    "tags",
    "truth_payload",
    "image_uri",
    "image_anchor_id",
    "preset_id",
    "publisher_id",
    "author_id",
    "rarity",
    "faction",
    "parent_local_id",
    "parent_card_id",
    "parent_id",
    "activation_prob",
    "schedule",
    "scheduled_at",
    "success_criteria",
    "failure_outcome",
    "metadata",
    "extensions",
    "preview_scheduled_at",
    "variants",
    "scenario_id",
    *_RELATIVE_KEYS.keys(),
}

_VARIANT_KNOWN_KEYS = {
    "local_id",
    "variant_id",
    "id",
    "card_local_id",
    "card_id",
    "card_ref",
    "parent_variant_local_id",
    "parent_variant_id",
    "parent_id",
    "text",
    "author_id",
    "kind",
    "symbols",
    "tags",
    "truth_payload",
    "image_uri",
    "image_anchor_id",
    "preset_id",
    "publisher_id",
    "rarity",
    "faction",
    "mutation_depth",
    "influence_cost",
    "risk_roll",
    "metadata",
    "phase",
    "source",
    "extensions",
}

_STORE_KNOWN_KEYS = {
    "kind",
    "price_cash",
    "description",
    "requires_symbols",
    "trigger_mode",
    "tags",
    "rarity",
    "chain_kind",
    "chain_defaults",
    "chain_tree",
    "enabled",
}

_CHAIN_NODE_KNOWN_KEYS = {
    "node_id",
    "kind",
    "text",
    "scheduled_delay_seconds",
    "activation_prob",
    "symbols",
    "tags",
    "truth_payload",
    "parent_node_id",
}

_PACKAGE_KNOWN_KEYS = {
    "format",
    "format_version",
    "package_version",
    "package_id",
    "scenario_id",
    "template",
    "template_id",
    "template_version",
    "name",
    "description",
    "metadata",
    "background_story",
    "worldview",
    "news_store_items",
    "store_items",
    "cards",
    "variants",
    "extensions",
    "source_format_version",
    "created_at",
    "updated_at",
    "exported_at",
    "warnings",
}



def _check_string_list(value: Any, path: str, errors: List[Dict[str, str]], *, default: Optional[List[str]] = None) -> List[str]:
    if value is None:
        return list(default or [])
    if not isinstance(value, list):
        errors.append(error("INVALID_LIST", path, "must be a list of strings"))
        return []
    out: List[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            errors.append(error("INVALID_LIST_ITEM", f"{path}[{index}]", "must be a string"))
            continue
        out.append(item)
    return out


def _check_dict(value: Any, path: str, errors: List[Dict[str, str]], *, default: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if value is None:
        return dict(default or {})
    if not isinstance(value, dict):
        errors.append(error("INVALID_OBJECT", path, "must be an object"))
        return dict(default or {})
    return _deepcopy(value)


def normalize_worldview(raw: Any, path: str, errors: List[Dict[str, str]]) -> Dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        errors.append(error("INVALID_WORLDVIEW", path, "worldview must be an object"))
        return {}
    out = _deepcopy(raw)
    out["featured_symbols"] = _check_string_list(raw.get("featured_symbols"), f"{path}.featured_symbols", errors)
    for key in ("market_open_note", "market_close_note", "holiday_note", "overview_note"):
        value = raw.get(key)
        if value is None:
            out[key] = ""
        elif not isinstance(value, str):
            errors.append(error("INVALID_WORLDVIEW", f"{path}.{key}", "must be a string"))
            out[key] = ""
    return out



def _validate_card_refs(
    refs_obj: Any,
    *,
    path: str,
    card_locals: Set[str],
    errors: List[Dict[str, str]],
) -> None:
    for ref_path, key, value, _owner in iter_reference_entries(refs_obj, path):
        for raw in _ref_value_strings(value):
            if raw in card_locals:
                continue
            if raw.startswith("external:"):
                continue
            errors.append(
                error(
                    "DANGLING_CARD_REFERENCE",
                    ref_path,
                    f"{key} references unknown card local id {raw!r}",
                )
            )
    _validate_world_action_refs(
        refs_obj,
        path=path,
        card_locals=card_locals,
        errors=errors,
    )


def _validate_world_action_refs(
    obj: Any,
    *,
    path: str,
    card_locals: Set[str],
    errors: List[Dict[str, str]],
) -> None:
    """Validate ``world_action.card_id`` local refs without breaking old raw ids."""

    if isinstance(obj, dict):
        for key, value in obj.items():
            key_str = str(key)
            child_path = f"{path}.{key_str}" if path else key_str
            if key_str == "world_action" and isinstance(value, dict):
                raw = value.get("card_id")
                if raw is not None:
                    if not isinstance(raw, str):
                        errors.append(
                            error(
                                "INVALID_WORLD_ACTION_CARD_REF",
                                f"{child_path}.card_id",
                                "world_action.card_id must be a string",
                            )
                        )
                    else:
                        candidate = raw.strip()
                        if (
                            candidate
                            and candidate not in card_locals
                            and not candidate.startswith("external:")
                            and not looks_like_room_known_card_ref(candidate)
                        ):
                            errors.append(
                                error(
                                    "DANGLING_CARD_REFERENCE",
                                    f"{child_path}.card_id",
                                    f"world_action.card_id references unknown card local id {candidate!r}; "
                                    "use external:<id> for an external/room-known card",
                                )
                            )
            if isinstance(value, (dict, list)):
                _validate_world_action_refs(
                    value,
                    path=child_path,
                    card_locals=card_locals,
                    errors=errors,
                )
    elif isinstance(obj, list):
        for index, item in enumerate(obj):
            if isinstance(item, (dict, list)):
                _validate_world_action_refs(
                    item,
                    path=f"{path}[{index}]",
                    card_locals=card_locals,
                    errors=errors,
                )


def _validate_chain_tree(
    raw_nodes: Any,
    *,
    path: str,
    card_locals: Set[str],
    errors: List[Dict[str, str]],
    default_kind: str = "RUMOR",
) -> List[Dict[str, Any]]:
    if raw_nodes is None:
        return []
    if not isinstance(raw_nodes, list):
        errors.append(error("INVALID_CHAIN_TREE", path, "chain_tree must be a list"))
        return []
    if len(raw_nodes) > MAX_CHAIN_NODES_PER_ITEM:
        errors.append(error("CHAIN_TREE_TOO_LARGE", path, f"chain_tree has {len(raw_nodes)} nodes (max {MAX_CHAIN_NODES_PER_ITEM})"))
    nodes: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for index, raw in enumerate(raw_nodes):
        node_path = f"{path}[{index}]"
        if not isinstance(raw, dict):
            errors.append(error("INVALID_CHAIN_NODE", node_path, "chain node must be an object"))
            continue
        node = _deepcopy(raw)
        node_id = node.get("node_id")
        if not isinstance(node_id, str) or not node_id.strip():
            errors.append(error("INVALID_CHAIN_NODE_ID", f"{node_path}.node_id", "node_id is required"))
            continue
        node_id = node_id.strip()
        if node_id in seen:
            errors.append(error("DUPLICATE_CHAIN_NODE_ID", f"{node_path}.node_id", f"duplicate chain node id {node_id!r}"))
            continue
        seen.add(node_id)
        node["node_id"] = node_id
        if not isinstance(node.get("kind"), str) or not node.get("kind", "").strip():
            node["kind"] = default_kind
        else:
            node["kind"] = str(node["kind"]).strip().upper()
        if "kind" in node and not isinstance(node.get("kind"), str):
            errors.append(error("INVALID_CHAIN_NODE", f"{node_path}.kind", "kind must be a string"))
        if "text" in node and node.get("text") is not None and not isinstance(node.get("text"), str):
            errors.append(error("INVALID_CHAIN_NODE", f"{node_path}.text", "text must be a string"))
        delay = node.get("scheduled_delay_seconds", 0)
        if not _is_number(delay) or float(delay) < 0:
            errors.append(error("INVALID_CHAIN_DELAY", f"{node_path}.scheduled_delay_seconds", "scheduled_delay_seconds must be a non-negative number"))
        prob = node.get("activation_prob", 1.0)
        if not _is_number(prob) or not 0.0 <= float(prob) <= 1.0:
            errors.append(error("INVALID_ACTIVATION_PROB", f"{node_path}.activation_prob", "activation_prob must be within 0..1"))
        node["symbols"] = _check_string_list(node.get("symbols"), f"{node_path}.symbols", errors)
        node["tags"] = _check_string_list(node.get("tags"), f"{node_path}.tags", errors)
        node["truth_payload"] = _check_dict(node.get("truth_payload"), f"{node_path}.truth_payload", errors)
        parent = node.get("parent_node_id")
        if parent is not None and (not isinstance(parent, str) or not parent.strip()):
            errors.append(error("INVALID_CHAIN_PARENT", f"{node_path}.parent_node_id", "parent_node_id must be null or a non-empty string"))
            node["parent_node_id"] = None
        elif isinstance(parent, str):
            node["parent_node_id"] = parent.strip()
        _validate_card_refs(node, path=node_path, card_locals=card_locals, errors=errors)
        nodes.append(node)

    node_ids = {n["node_id"] for n in nodes}
    parent_of = {n["node_id"]: n.get("parent_node_id") for n in nodes}
    for index, node in enumerate(nodes):
        parent = node.get("parent_node_id")
        if parent is None:
            continue
        if parent == node["node_id"]:
            errors.append(error("CHAIN_CYCLE", f"{path}[{index}].parent_node_id", f"chain node {node['node_id']!r} cannot parent itself"))
        elif parent not in node_ids:
            errors.append(error("CHAIN_PARENT_MISSING", f"{path}[{index}].parent_node_id", f"chain node parent {parent!r} does not exist in this store item"))
    # cycle detection
    state: Dict[str, int] = {}

    def _visit(node_id: str) -> bool:
        st = state.get(node_id, 0)
        if st == 1:
            return True
        if st == 2:
            return False
        state[node_id] = 1
        parent = parent_of.get(node_id)
        if parent and parent in parent_of and _visit(parent):
            return True
        state[node_id] = 2
        return False

    for node in nodes:
        if _visit(node["node_id"]):
            errors.append(error("CHAIN_CYCLE", path, "chain_tree contains a parent cycle"))
            break
    return nodes


def normalize_store_items(
    raw_items: Any,
    path: str,
    errors: List[Dict[str, str]],
    warnings: List[Dict[str, str]],
    *,
    card_locals: Optional[Set[str]] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    if raw_items is None:
        return [], 0
    if not isinstance(raw_items, list):
        errors.append(error("INVALID_STORE_ITEMS", path, "news_store_items must be a list"))
        return [], 0
    if len(raw_items) > MAX_STORE_ITEMS:
        errors.append(error("STORE_ITEMS_TOO_MANY", path, f"news_store_items has {len(raw_items)} items (max {MAX_STORE_ITEMS})"))
    card_locals = card_locals or set()
    items: List[Dict[str, Any]] = []
    seen_kinds: Dict[str, int] = {}
    total_chain_nodes = 0
    for index, raw in enumerate(raw_items):
        item_path = f"{path}[{index}]"
        if not isinstance(raw, dict):
            errors.append(error("INVALID_STORE_ITEM", item_path, "store item must be an object"))
            continue
        item = _deepcopy(raw)
        kind = item.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            errors.append(error("INVALID_STORE_KIND", f"{item_path}.kind", "kind is required"))
            continue
        kind_key = kind.strip()
        if kind_key.upper() in seen_kinds:
            warnings.append(
                warning(
                    "DUPLICATE_STORE_KIND",
                    f"{item_path}.kind",
                    f"store kind {kind_key!r} is already defined at index {seen_kinds[kind_key.upper()]}; purchase resolves the first matching kind",
                )
            )
        else:
            seen_kinds[kind_key.upper()] = index
        item["kind"] = kind_key
        price = item.get("price_cash", 0.0)
        if not _is_number(price) or float(price) < 0:
            errors.append(error("INVALID_STORE_PRICE", f"{item_path}.price_cash", "price_cash must be a non-negative number"))
            item["price_cash"] = 0.0
        trigger = str(item.get("trigger_mode") or "IMMEDIATE").strip().upper()
        if trigger not in {"IMMEDIATE", "MANUAL", "AUTO_CHAIN"}:
            errors.append(error("INVALID_TRIGGER_MODE", f"{item_path}.trigger_mode", "trigger_mode must be IMMEDIATE, MANUAL or AUTO_CHAIN"))
        item["trigger_mode"] = trigger
        if item.get("chain_kind") is not None and not isinstance(item.get("chain_kind"), str):
            errors.append(error("INVALID_CHAIN_KIND", f"{item_path}.chain_kind", "chain_kind must be a string or null"))
        item["chain_defaults"] = _check_dict(item.get("chain_defaults"), f"{item_path}.chain_defaults", errors)
        item["tags"] = _check_string_list(item.get("tags"), f"{item_path}.tags", errors)
        item["requires_symbols"] = bool(item.get("requires_symbols", False))
        item["enabled"] = bool(item.get("enabled", True))
        item["description"] = str(item.get("description") or "")
        item["rarity"] = str(item.get("rarity") or "COMMON").strip().upper() or "COMMON"
        item["chain_tree"] = _validate_chain_tree(
            item.get("chain_tree"),
            path=f"{item_path}.chain_tree",
            card_locals=card_locals,
            errors=errors,
            default_kind=str(item.get("kind") or "RUMOR").upper(),
        )
        total_chain_nodes += len(item["chain_tree"])
        # card refs anywhere else on the store item (e.g. chain_defaults)
        _validate_card_refs({k: v for k, v in item.items() if k != "chain_tree"}, path=item_path, card_locals=card_locals, errors=errors)
        items.append(item)
    if total_chain_nodes > MAX_CHAIN_NODES_TOTAL:
        errors.append(error("CHAIN_NODES_TOO_MANY", path, f"total chain nodes {total_chain_nodes} exceeds {MAX_CHAIN_NODES_TOTAL}"))
    return items, total_chain_nodes


def _normalize_world_v1(
    success_criteria: Dict[str, Any],
    path: str,
    errors: List[Dict[str, str]],
    card_locals: Set[str],
) -> Dict[str, Any]:
    out = _deepcopy(success_criteria)
    if "world_v1" not in success_criteria:
        return out
    world = success_criteria.get("world_v1")
    if not isinstance(world, dict):
        errors.append(error("INVALID_WORLD_V1", f"{path}.world_v1", "world_v1 must be an object"))
        return out
    allowed = {
        "min_window_seconds",
        "min_cash",
        "active_symbol",
        "company_state",
        "requires_broadcast_card",
        "excludes_broadcast_card",
        "world_fact",
        "excludes_world_fact",
    }
    unknown = set(world.keys()) - allowed
    if unknown:
        errors.append(error("UNKNOWN_WORLD_V1_CONDITION", f"{path}.world_v1", f"unknown world_v1 condition(s): {sorted(unknown)}"))
    if "min_window_seconds" in world:
        value = world.get("min_window_seconds")
        if not _is_number(value) or float(value) < 0:
            errors.append(error("INVALID_WORLD_V1", f"{path}.world_v1.min_window_seconds", "min_window_seconds must be a non-negative number"))
    if "min_cash" in world:
        spec = world.get("min_cash")
        if not isinstance(spec, dict) or not isinstance(spec.get("account_id"), str) or not spec.get("account_id", "").strip():
            errors.append(error("INVALID_WORLD_V1", f"{path}.world_v1.min_cash", "min_cash needs account_id"))
        if not isinstance(spec, dict) or not _is_number(spec.get("amount")) or float(spec.get("amount", -1)) < 0:
            errors.append(error("INVALID_WORLD_V1", f"{path}.world_v1.min_cash", "min_cash needs a non-negative amount"))
    if "active_symbol" in world:
        value = world.get("active_symbol")
        if not isinstance(value, str) or not value.strip():
            errors.append(error("INVALID_WORLD_V1", f"{path}.world_v1.active_symbol", "active_symbol must be a non-empty string"))
    if "company_state" in world:
        spec = world.get("company_state")
        if (
            not isinstance(spec, dict)
            or not isinstance(spec.get("symbol"), str)
            or not spec.get("symbol")
            or not isinstance(spec.get("state"), str)
            or spec.get("state") not in _COMPANY_STATES
        ):
            errors.append(error("INVALID_WORLD_V1", f"{path}.world_v1.company_state", "company_state needs symbol and a known state"))
    for key in ("requires_broadcast_card", "excludes_broadcast_card"):
        if key in world:
            value = world.get(key)
            if not isinstance(value, str) or not value.strip():
                errors.append(error("INVALID_WORLD_V1", f"{path}.world_v1.{key}", f"{key} must be a card id"))
            else:
                raw = value.strip()
                if raw not in card_locals and not raw.startswith("external:"):
                    errors.append(error("DANGLING_CARD_REFERENCE", f"{path}.world_v1.{key}", f"{key} references unknown card local id {raw!r}"))
    for key in ("world_fact", "excludes_world_fact"):
        if key in world:
            _validate_fact_specs(world.get(key), f"{path}.world_v1.{key}", errors)
    return out


def _validate_fact_specs(value: Any, path: str, errors: List[Dict[str, str]]) -> None:
    if isinstance(value, dict):
        specs = [value]
    elif isinstance(value, list) and value:
        specs = value
    else:
        errors.append(error("INVALID_WORLD_FACT_SPEC", path, "world fact condition must be an object or a non-empty list"))
        return
    for index, spec in enumerate(specs):
        spec_path = f"{path}[{index}]" if isinstance(value, list) else path
        if not isinstance(spec, dict) or set(spec.keys()) - {"fact_key", "status"}:
            errors.append(error("INVALID_WORLD_FACT_SPEC", spec_path, "invalid world fact condition"))
            continue
        if not isinstance(spec.get("fact_key"), str) or not spec.get("fact_key", "").strip():
            errors.append(error("INVALID_WORLD_FACT_SPEC", f"{spec_path}.fact_key", "fact_key is required"))
        raw_statuses = spec.get("status", ["OCCURRED"])
        statuses = list(raw_statuses) if isinstance(raw_statuses, (list, tuple)) else [raw_statuses]
        if not statuses:
            errors.append(error("INVALID_WORLD_FACT_SPEC", f"{spec_path}.status", "status must not be empty"))
        for status in statuses:
            if not isinstance(status, str) or status.strip().upper() not in _WORLD_FACT_CONDITION_STATES:
                errors.append(error("INVALID_WORLD_FACT_SPEC", f"{spec_path}.status", f"unknown fact status {status!r}"))


def _validate_parent_graph(
    parent_map: Dict[str, Optional[str]],
    *,
    kind: str,
    path_prefix: str,
    errors: List[Dict[str, str]],
    max_depth: int,
) -> None:
    cycle_code = "CARD_PARENT_CYCLE" if kind == "card" else "VARIANT_PARENT_CYCLE"
    missing_code = "CARD_PARENT_MISSING" if kind == "card" else "VARIANT_PARENT_MISSING"
    self_code = "CARD_PARENT_SELF" if kind == "card" else "VARIANT_PARENT_SELF"
    depth_code = "CARD_PARENT_DEPTH" if kind == "card" else "VARIANT_PARENT_DEPTH"
    reported_cycle = False
    for local_id, parent in parent_map.items():
        if parent is None:
            continue
        if parent.startswith("external:"):
            # Explicit cross-scenario reference; not an internal dangling id.
            continue
        if parent == local_id:
            errors.append(error(self_code, f"{path_prefix}[{local_id}].parent", f"{kind} {local_id!r} cannot be its own parent"))
            continue
        if parent not in parent_map:
            errors.append(error(missing_code, f"{path_prefix}[{local_id}].parent", f"{kind} {local_id!r} references missing parent {parent!r}"))
            continue
        depth = 0
        cursor: Optional[str] = parent
        seen: Set[str] = {local_id}
        while cursor is not None:
            if cursor in seen:
                if not reported_cycle:
                    errors.append(error(cycle_code, f"{path_prefix}[{local_id}].parent", f"{kind} parent graph contains a cycle"))
                    reported_cycle = True
                break
            seen.add(cursor)
            depth += 1
            if depth > max_depth:
                errors.append(error(depth_code, f"{path_prefix}[{local_id}].parent", f"{kind} parent depth exceeds {max_depth}"))
                break
            cursor = parent_map.get(cursor)


def _parse_cards_and_variants(
    raw: Dict[str, Any],
    errors: List[Dict[str, str]],
    warnings: List[Dict[str, str]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    raw_cards = raw.get("cards")
    if raw_cards is None:
        raw_cards = []
    if not isinstance(raw_cards, list):
        errors.append(error("INVALID_CARDS", "cards", "cards must be a list"))
        raw_cards = []
    if len(raw_cards) > MAX_CARDS:
        errors.append(error("CARDS_TOO_MANY", "cards", f"cards has {len(raw_cards)} entries (max {MAX_CARDS})"))

    # Pass 1: collect local ids in authored order.
    raw_with_id: List[Tuple[Dict[str, Any], str, int]] = []
    seen_card_ids: Dict[str, int] = {}
    for index, raw_card in enumerate(raw_cards):
        if not isinstance(raw_card, dict):
            errors.append(error("INVALID_CARD", f"cards[{index}]", "card must be an object"))
            continue
        raw_local = raw_card.get("local_id") or raw_card.get("card_id") or raw_card.get("id")
        if not isinstance(raw_local, str) or not raw_local.strip():
            errors.append(error("MISSING_CARD_ID", f"cards[{index}]", "card needs local_id (or card_id)"))
            continue
        local_id = raw_local.strip()
        if local_id in seen_card_ids:
            errors.append(error("DUPLICATE_CARD_ID", f"cards[{index}].local_id", f"duplicate card local id {local_id!r} (first at cards[{seen_card_ids[local_id]}])"))
            continue
        seen_card_ids[local_id] = index
        raw_with_id.append((raw_card, local_id, index))
    card_locals = set(seen_card_ids)

    # Pass 2: normalize card fields.
    cards: List[Dict[str, Any]] = []
    raw_variant_entries: List[Tuple[int, Dict[str, Any], Optional[str]]] = []
    for raw_card, local_id, index in raw_with_id:
        path = f"cards[{index}]"
        card: Dict[str, Any] = {"local_id": local_id}
        kind = raw_card.get("kind", "RUMOR")
        if not isinstance(kind, str) or not kind.strip():
            errors.append(error("INVALID_CARD_KIND", f"{path}.kind", "kind must be a non-empty string"))
            kind = "RUMOR"
        card["kind"] = kind.strip().upper()
        text = raw_card.get("text")
        if text is not None and not isinstance(text, str):
            errors.append(error("INVALID_CARD_TEXT", f"{path}.text", "text must be a string or null"))
            text = None
        card["text"] = text
        card["symbols"] = _check_string_list(raw_card.get("symbols"), f"{path}.symbols", errors)
        card["tags"] = _check_string_list(raw_card.get("tags"), f"{path}.tags", errors)
        card["truth_payload"] = _check_dict(raw_card.get("truth_payload"), f"{path}.truth_payload", errors)
        for key in ("image_uri", "image_anchor_id", "preset_id", "publisher_id", "author_id"):
            value = raw_card.get(key)
            if value is not None and not isinstance(value, str):
                errors.append(error("INVALID_CARD_FIELD", f"{path}.{key}", f"{key} must be a string or null"))
                value = None
            card[key] = value
        rarity = raw_card.get("rarity")
        if rarity is None or (isinstance(rarity, str) and not rarity.strip()):
            rarity = "COMMON"
        elif not isinstance(rarity, str):
            errors.append(error("INVALID_RARITY", f"{path}.rarity", "rarity must be a string"))
            rarity = "COMMON"
        card["rarity"] = str(rarity).strip().upper() or "COMMON"
        faction = raw_card.get("faction")
        if faction is not None and not isinstance(faction, str):
            errors.append(error("INVALID_FACTION", f"{path}.faction", "faction must be a string or null"))
            faction = None
        card["faction"] = (faction.strip() or None) if isinstance(faction, str) else None

        parent = raw_card.get("parent_local_id")
        if parent is None:
            parent = raw_card.get("parent_card_id")
        if parent is None:
            parent = raw_card.get("parent_id")
        if parent is not None:
            if not isinstance(parent, str) or not parent.strip():
                errors.append(error("INVALID_CARD_PARENT", f"{path}.parent_local_id", "parent reference must be null or a non-empty string"))
                parent = None
            else:
                parent = parent.strip()
        card["parent_local_id"] = parent

        prob = raw_card.get("activation_prob", 1.0)
        if not _is_number(prob) or not 0.0 <= float(prob) <= 1.0:
            errors.append(error("INVALID_ACTIVATION_PROB", f"{path}.activation_prob", "activation_prob must be within 0..1"))
            prob = 1.0
        card["activation_prob"] = float(prob)

        sc_raw = raw_card.get("success_criteria")
        if sc_raw is None:
            sc_raw = {}
        if not isinstance(sc_raw, dict):
            errors.append(error("INVALID_SUCCESS_CRITERIA", f"{path}.success_criteria", "success_criteria must be an object"))
            sc_raw = {}
        card["success_criteria"] = _normalize_world_v1(sc_raw, f"{path}.success_criteria", errors, card_locals)
        fo_raw = raw_card.get("failure_outcome")
        if fo_raw is None:
            fo_raw = {}
        if not isinstance(fo_raw, dict):
            errors.append(error("INVALID_FAILURE_OUTCOME", f"{path}.failure_outcome", "failure_outcome must be an object"))
            fo_raw = {}
        if "text" in fo_raw and fo_raw.get("text") is not None and not isinstance(fo_raw.get("text"), str):
            errors.append(error("INVALID_FAILURE_OUTCOME", f"{path}.failure_outcome.text", "text must be a string"))
        card["failure_outcome"] = _deepcopy(fo_raw)
        card["metadata"] = _check_dict(raw_card.get("metadata"), f"{path}.metadata", errors)
        ext = {k: _deepcopy(v) for k, v in raw_card.items() if k not in _CARD_KNOWN_KEYS}
        if isinstance(raw_card.get("extensions"), dict):
            ext.update(_deepcopy(raw_card["extensions"]))
        card["extensions"] = ext

        schedule, preview = normalize_schedule(raw_card, path, errors)
        card["schedule"] = schedule
        card["scheduled_at"] = preview
        card["preview_scheduled_at"] = preview

        variants_raw = raw_card.get("variants")
        if variants_raw is not None:
            if not isinstance(variants_raw, list):
                errors.append(error("INVALID_VARIANTS", f"{path}.variants", "variants must be a list"))
            else:
                for variant_index, raw_variant in enumerate(variants_raw):
                    raw_variant_entries.append((index, raw_variant, local_id))
        cards.append(card)

    # Top-level variants (legacy / alternative layout).
    for v_index, raw_variant in enumerate(raw.get("variants") or [] if isinstance(raw.get("variants"), list) else []):
        raw_variant_entries.append((v_index, raw_variant, None))
    if raw.get("variants") is not None and not isinstance(raw.get("variants"), list):
        errors.append(error("INVALID_VARIANTS", "variants", "variants must be a list"))

    # Need quick card lookup for defaults.
    card_by_local = {c["local_id"]: c for c in cards}

    # Pass 3: variants.
    parsed_variants: List[Dict[str, Any]] = []
    seen_variant_ids: Dict[str, Tuple[int, bool]] = {}
    for order, (raw_variant, implied_card) in enumerate([(item[1], item[2]) for item in raw_variant_entries]):
        path = f"variants[{order}]"
        if not isinstance(raw_variant, dict):
            errors.append(error("INVALID_VARIANT", path, "variant must be an object"))
            continue
        raw_local = raw_variant.get("local_id") or raw_variant.get("variant_id") or raw_variant.get("id")
        if not isinstance(raw_local, str) or not raw_local.strip():
            errors.append(error("MISSING_VARIANT_ID", path, "variant needs local_id (or variant_id)"))
            continue
        local_id = raw_local.strip()
        if local_id in seen_variant_ids:
            first_order, first_embedded = seen_variant_ids[local_id]
            # Our v2 export emits both per-card ``variants`` and a flattened
            # top-level ``variants`` list.  Tolerate that duplication (embedded
            # wins); a real duplicate within the same layout is still rejected.
            if implied_card is None and first_embedded:
                continue
            errors.append(error("DUPLICATE_VARIANT_ID", f"{path}.local_id", f"duplicate variant local id {local_id!r} (first at variants[{first_order}])"))
            continue
        seen_variant_ids[local_id] = (order, implied_card is not None)

        card_local = raw_variant.get("card_local_id") or raw_variant.get("card_id") or raw_variant.get("card_ref") or implied_card
        if not isinstance(card_local, str) or not card_local.strip():
            errors.append(error("VARIANT_CARD_MISSING", path, "variant needs card_local_id"))
            continue
        card_local = card_local.strip()
        if implied_card is not None and card_local != implied_card:
            errors.append(error("VARIANT_CARD_MISMATCH", f"{path}.card_local_id", f"embedded variant declares card {card_local!r} but is nested under {implied_card!r}"))
            continue
        if card_local not in card_by_local:
            errors.append(error("VARIANT_CARD_MISSING", f"{path}.card_local_id", f"variant references unknown card {card_local!r}"))
            continue
        card = card_by_local[card_local]

        parent = raw_variant.get("parent_variant_local_id")
        if parent is None:
            parent = raw_variant.get("parent_variant_id")
        if parent is None:
            parent = raw_variant.get("parent_id")
        if parent is not None:
            if not isinstance(parent, str) or not parent.strip():
                errors.append(error("INVALID_VARIANT_PARENT", f"{path}.parent_variant_local_id", "parent variant must be null or a non-empty string"))
                parent = None
            else:
                parent = parent.strip()

        phase = raw_variant.get("phase")
        if phase is not None and str(phase).strip().lower() not in {"prewritten", "template"}:
            errors.append(error("INVALID_VARIANT_PHASE", f"{path}.phase", "only prewritten authoring variants may be imported into a template package"))
        source = str(raw_variant.get("source") or "template").strip().lower() or "template"
        text = raw_variant.get("text", "")
        if text is None:
            text = ""
        if not isinstance(text, str):
            errors.append(error("INVALID_VARIANT_TEXT", f"{path}.text", "text must be a string"))
            text = ""
        symbols = raw_variant.get("symbols")
        if symbols is None:
            symbols = card["symbols"]
        tags = raw_variant.get("tags")
        if tags is None:
            tags = card["tags"]
        truth = raw_variant.get("truth_payload")
        if truth is None:
            truth = card["truth_payload"]
        mutation_depth = raw_variant.get("mutation_depth", 0)
        if not isinstance(mutation_depth, int) or isinstance(mutation_depth, bool) or mutation_depth < 0:
            errors.append(error("INVALID_MUTATION_DEPTH", f"{path}.mutation_depth", "mutation_depth must be a non-negative integer"))
            mutation_depth = 0
        influence_cost = raw_variant.get("influence_cost", 0.0)
        if not _is_number(influence_cost) or float(influence_cost) < 0:
            errors.append(error("INVALID_INFLUENCE_COST", f"{path}.influence_cost", "influence_cost must be a non-negative number"))
            influence_cost = 0.0
        variant = {
            "local_id": local_id,
            "card_local_id": card_local,
            "parent_variant_local_id": parent,
            "phase": "prewritten",
            "source": source,
            "kind": str(raw_variant.get("kind") or card["kind"]).strip().upper() or card["kind"],
            "text": text,
            "author_id": raw_variant.get("author_id"),
            "symbols": _check_string_list(symbols, f"{path}.symbols", errors),
            "tags": _check_string_list(tags, f"{path}.tags", errors),
            "truth_payload": _check_dict(truth, f"{path}.truth_payload", errors),
            "image_uri": raw_variant.get("image_uri", card.get("image_uri")),
            "image_anchor_id": raw_variant.get("image_anchor_id", card.get("image_anchor_id")),
            "preset_id": raw_variant.get("preset_id", card.get("preset_id")),
            "publisher_id": raw_variant.get("publisher_id"),
            "rarity": str(raw_variant.get("rarity") or card["rarity"]).strip().upper() or card["rarity"],
            "faction": (str(raw_variant.get("faction")).strip() or None) if raw_variant.get("faction") is not None else card["faction"],
            "mutation_depth": int(mutation_depth),
            "influence_cost": float(influence_cost),
            "risk_roll": _check_dict(raw_variant.get("risk_roll"), f"{path}.risk_roll", errors),
            "metadata": _check_dict(raw_variant.get("metadata"), f"{path}.metadata", errors),
            "extensions": {
                k: _deepcopy(v)
                for k, v in raw_variant.items()
                if k not in _VARIANT_KNOWN_KEYS
            },
        }
        # Shallow string validation for optional scalar fields.
        for key in ("author_id", "image_uri", "image_anchor_id", "preset_id", "publisher_id"):
            if variant.get(key) is not None and not isinstance(variant.get(key), str):
                errors.append(error("INVALID_VARIANT_FIELD", f"{path}.{key}", f"{key} must be a string or null"))
                variant[key] = None
        parsed_variants.append(variant)

    # Populate each card's variant list.
    variants_by_card: Dict[str, List[Dict[str, Any]]] = {c["local_id"]: [] for c in cards}
    for variant in parsed_variants:
        variants_by_card.setdefault(variant["card_local_id"], []).append(variant)
    for card in cards:
        card["variants"] = variants_by_card.get(card["local_id"], [])

    # Counts / limits.
    if len(parsed_variants) > MAX_VARIANTS_TOTAL:
        errors.append(error("VARIANTS_TOO_MANY", "variants", f"variant count {len(parsed_variants)} exceeds {MAX_VARIANTS_TOTAL}"))
    for card in cards:
        if len(card["variants"]) > MAX_VARIANTS_PER_CARD:
            errors.append(error("CARD_VARIANTS_TOO_MANY", f"cards[{card['local_id']}].variants", f"card has {len(card['variants'])} variants (max {MAX_VARIANTS_PER_CARD})"))

    return cards, parsed_variants


def normalize_world_package(raw: Any) -> Dict[str, Any]:
    """Validate and normalize a v1/v2 world package.

    Raises :class:`WorldPackageError` with a readable report on any error.
    The returned package always uses canonical v2 structure.
    """

    errors: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = []
    if not isinstance(raw, dict):
        raise WorldPackageError(
            "package must be a JSON object",
            report={"ok": False, "errors": [error("INVALID_PACKAGE", "", "package must be a JSON object")], "warnings": []},
        )
    try:
        serialized = json.dumps(raw, ensure_ascii=False).encode("utf-8")
        if len(serialized) > MAX_PACKAGE_BYTES:
            errors.append(error("PACKAGE_TOO_LARGE", "", f"package is {len(serialized)} bytes (max {MAX_PACKAGE_BYTES})"))
    except (TypeError, ValueError):
        errors.append(error("INVALID_PACKAGE", "", "package is not JSON-serializable"))

    fmt = raw.get("format")
    if fmt not in (None, "", WORLD_PACKAGE_FORMAT):
        errors.append(error("UNKNOWN_PACKAGE_FORMAT", "format", f"unsupported package format {fmt!r}"))
    version_raw = raw.get("format_version", raw.get("package_version", 1))
    try:
        format_version = int(version_raw)
    except (TypeError, ValueError):
        format_version = -1
    if format_version not in SUPPORTED_FORMAT_VERSIONS:
        errors.append(error("UNSUPPORTED_FORMAT_VERSION", "format_version", f"unsupported format_version {version_raw!r}; supported: {list(SUPPORTED_FORMAT_VERSIONS)}"))

    metadata = _check_dict(raw.get("metadata"), "metadata", errors)
    top_level_extensions = {
        str(k): _deepcopy(v)
        for k, v in raw.items()
        if str(k) not in _PACKAGE_KNOWN_KEYS
    }
    if isinstance(raw.get("extensions"), dict):
        top_level_extensions.update(_deepcopy(raw["extensions"]))
    template_raw = raw.get("template")
    if template_raw is not None and not isinstance(template_raw, dict):
        errors.append(error("INVALID_TEMPLATE_METADATA", "template", "template must be an object"))
        template_raw = {}
    template_raw = template_raw or {}
    template = {
        "template_id": template_raw.get("template_id") or metadata.get("template_id") or raw.get("template_id") or raw.get("scenario_id"),
        "version": template_raw.get("version", template_raw.get("template_version", metadata.get("template_version", raw.get("template_version")))),
        "name": template_raw.get("name", metadata.get("name", raw.get("name", ""))) or "",
        "description": template_raw.get("description", metadata.get("description", raw.get("description", ""))) or "",
    }
    if isinstance(template.get("version"), str) and template["version"].strip().isdigit():
        template["version"] = int(template["version"].strip())
    if template.get("version") is not None and not isinstance(template.get("version"), int):
        errors.append(error("INVALID_TEMPLATE_METADATA", "template.version", "version must be an integer or null"))
        template["version"] = None
    if template.get("template_id") is not None:
        if not isinstance(template.get("template_id"), str) or not template.get("template_id", "").strip():
            errors.append(error("INVALID_TEMPLATE_METADATA", "template.template_id", "template_id must be a non-empty string"))
            template["template_id"] = None
        else:
            template["template_id"] = template["template_id"].strip()

    background_story = raw.get("background_story", "")
    if background_story is None:
        background_story = ""
    if not isinstance(background_story, str):
        errors.append(error("INVALID_BACKGROUND_STORY", "background_story", "background_story must be a string"))
        background_story = ""
    worldview = normalize_worldview(raw.get("worldview"), "worldview", errors)

    cards, variants = _parse_cards_and_variants(raw, errors, warnings)
    card_locals = {c["local_id"] for c in cards}
    variant_locals = {v["local_id"] for v in variants}

    # Re-validate chain-tree card references now that card ids are known.
    raw_store_items = raw.get("news_store_items", raw.get("store_items"))
    store_items, _total_nodes = normalize_store_items(
        raw_store_items,
        "news_store_items",
        errors,
        warnings,
        card_locals=card_locals,
    )

    # Parent graph checks.
    _validate_parent_graph(
        {c["local_id"]: c["parent_local_id"] for c in cards},
        kind="card",
        path_prefix="cards",
        errors=errors,
        max_depth=MAX_PARENT_DEPTH,
    )
    _validate_parent_graph(
        {v["local_id"]: v["parent_variant_local_id"] for v in variants},
        kind="variant",
        path_prefix="variants",
        errors=errors,
        max_depth=MAX_VARIANT_DEPTH,
    )

    # Generic reference checks (world_v1 refs already checked above).
    for card in cards:
        for field in ("success_criteria", "failure_outcome", "metadata", "extensions"):
            _validate_card_refs(card.get(field), path=f"cards[{card['local_id']}].{field}", card_locals=card_locals, errors=errors)
    for variant in variants:
        for field in ("metadata", "extensions"):
            _validate_card_refs(variant.get(field), path=f"variants[{variant['local_id']}].{field}", card_locals=card_locals, errors=errors)
    _validate_card_refs(metadata, path="metadata", card_locals=card_locals, errors=errors)
    _validate_card_refs(top_level_extensions, path="extensions", card_locals=card_locals, errors=errors)

    if errors:
        raise WorldPackageError(
            "world package validation failed",
            report={"ok": False, "errors": errors, "warnings": warnings},
        )

    normalized = {
        "format": WORLD_PACKAGE_FORMAT,
        "format_version": WORLD_PACKAGE_FORMAT_VERSION,
        "package_id": str(raw.get("package_id") or ""),
        "scenario_id": raw.get("scenario_id"),
        "template": template,
        "metadata": metadata,
        "background_story": background_story,
        "worldview": worldview,
        "news_store_items": store_items,
        "cards": cards,
        "extensions": top_level_extensions,
        "source_format_version": format_version,
        "warnings": warnings,
    }
    return normalized


def validate_world_package(raw: Any) -> Dict[str, Any]:
    """Return a readable validation report without raising."""

    try:
        normalized = normalize_world_package(raw)
    except WorldPackageError as exc:
        return {"ok": False, "errors": exc.errors, "warnings": exc.warnings, "normalized": None}
    return {"ok": True, "errors": [], "warnings": normalized.get("warnings", []), "normalized": normalized}


__all__ = [
    "MAX_ABSOLUTE_YEAR",
    "MAX_CARDS",
    "MAX_CHAIN_NODES_PER_ITEM",
    "MAX_CHAIN_NODES_TOTAL",
    "MIN_ABSOLUTE_YEAR",
    "WorldPackageError",
    "WorldScenarioConflictError",
    "WorldTemplateError",
    "WorldTemplateNotFoundError",
    "normalize_world_package",
    "package_content_hash",
    "semantic_package_view",
    "validate_world_package",
]
