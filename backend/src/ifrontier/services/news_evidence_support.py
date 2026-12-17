"""Shared helpers for the evidence-pack service modules.

Moved verbatim from the former single ``news_evidence`` service module: tiny
formatting/validation helpers and the item/disclosure view projections used by
the pack, retrieval, case, contract and disclosure mixins.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from ifrontier.services.news_evidence_sources import (
    EvidenceError,
    STATUS_INVALID,
    STATUS_UNAVAILABLE,
    normalize_identity,
)
from ifrontier.services.attestation_world import (
    NOT_INITIALIZED_CAVEAT,
    attestation_schema_status,
    news_evidence_schema_status,
)

__all__ = [
    "PURPOSES",
    "SCOPE_TYPES",
    "_BINDABLE_CONTRACT_STATUS",
    "_DEFAULT_CASE_VISIBILITY",
    "_err",
    "_not_initialized_result",
    "_schema_ready_or_not_initialized",
    "_norm_purpose",
    "_normalize_str_list",
    "_version_id",
    "_dedupe",
    "_item_view",
    "_disclosure_public_view",
    "_disclosure_owner_view",
]


PURPOSES = frozenset({"CASE", "CONTRACT", "DISPUTE", "GENERAL"})
SCOPE_TYPES = frozenset({"PUBLIC", "CASE", "CONTRACT", "READERS"})
_BINDABLE_CONTRACT_STATUS = "DRAFT"
_DEFAULT_CASE_VISIBILITY = "CASE"


def _err(status: str, reason: str = "") -> dict[str, Any]:
    return {"ok": False, "status": status, "reason": reason or status}


def _not_initialized_result(schema: str) -> dict[str, Any]:
    """Structured read-only refusal for a room whose module tables are absent."""
    key = str(schema or "news_evidence")
    status = attestation_schema_status() if key == "attestation" else news_evidence_schema_status()
    return {
        "ok": False,
        "status": STATUS_UNAVAILABLE,
        "reason": f"{key}_schema_not_initialized",
        "initialization": {
            "status": "not_initialized",
            "schema": key,
            "missing_tables": list(status.get("missing_tables") or []),
            "note": NOT_INITIALIZED_CAVEAT,
        },
    }


def _schema_ready_or_not_initialized(schema: str) -> dict[str, Any] | None:
    """Return ``None`` when ready, otherwise a structured refusal result."""
    key = str(schema or "news_evidence")
    status = attestation_schema_status() if key == "attestation" else news_evidence_schema_status()
    if status.get("schema_ready"):
        return None
    return _not_initialized_result(key)


def _norm_purpose(value: object) -> str:
    purpose = str(value or "DISPUTE").strip().upper()
    if purpose not in PURPOSES:
        raise EvidenceError(STATUS_INVALID, "purpose must be CASE, CONTRACT, DISPUTE or GENERAL")
    return purpose


def _normalize_str_list(value: object, *, name: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw = [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw = list(value)
    else:
        raise EvidenceError(STATUS_INVALID, f"{name} must be a list of identities")
    out: list[str] = []
    for item in raw:
        norm = normalize_identity(item)
        if not norm:
            continue
        if norm not in out:
            out.append(norm)
    return out


def _version_id(item: Mapping[str, Any]) -> str | None:
    snapshot = item.get("snapshot") or {}
    for key in ("variant_id", "event_id", "claim_id", "message_id", "declaration_id"):
        value = snapshot.get(key)
        if value:
            return str(value)
    return None


def _dedupe(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for item in items:
        groups.setdefault(str(item.get("source_group") or ""), []).append(item)
    group_views = []
    for group, members in sorted(groups.items(), key=lambda pair: (pair[0], str(pair[1][0].get("item_id") or ""))):
        group_views.append(
            {
                "source_group": group,
                "item_ids": [str(m.get("item_id") or "") for m in members],
                "count": len(members),
                "kinds": sorted({str(m.get("kind") or "") for m in members}),
                "labels": [str(m.get("label") or "") for m in members],
                "independent": True,
            }
        )
    total = len(items)
    unique = len(group_views)
    return {
        "source_groups": group_views,
        "dedupe": {
            "total_items": total,
            "unique_source_groups": unique,
            "duplicate_items": total - unique,
            "independent_group_count": unique,
        },
    }


def _item_view(item: Mapping[str, Any]) -> dict[str, Any]:
    snapshot = dict(item.get("snapshot") or {})
    version_id = _version_id(item)
    parent_version = (
        snapshot.get("parent_variant_id")
        or snapshot.get("supersedes_claim_id")
        or snapshot.get("parent_version_id")
    )
    root_version = snapshot.get("root_variant_id") or snapshot.get("root_claim_id")
    relation = snapshot.get("version_relation")
    if relation is None and snapshot.get("supersedes_claim_id"):
        relation = "correction"
    return {
        "item_id": str(item.get("item_id") or ""),
        "pack_id": str(item.get("pack_id") or ""),
        "position": int(item.get("position") or 0),
        "kind": str(item.get("kind") or ""),
        "label": str(item.get("label") or ""),
        "evidence_key": str(item.get("evidence_key") or ""),
        "version_id": version_id,
        "content_digest": str(item.get("content_digest") or ""),
        "text_digest": item.get("text_digest"),
        "source_group": str(item.get("source_group") or ""),
        "source_group_source": str(item.get("source_group_source") or "derived"),
        "visibility_class": str(item.get("visibility_class") or "PRIVATE"),
        "sharing": str(item.get("sharing") or "CASE"),
        "draft": bool(item.get("draft")),
        "authorized_readers": list(item.get("authorized_readers") or []),
        "assertion_only": bool(item.get("assertion_only")),
        "permissions": dict(item.get("permissions") or {}),
        "permission_basis": list(item.get("permission_basis") or []),
        "obtained_at": item.get("obtained_at"),
        "delivered_at": item.get("delivered_at"),
        "disclosed_at": item.get("disclosed_at"),
        "version": {
            "kind": str(item.get("kind") or ""),
            "version_id": version_id,
            "content_digest": str(item.get("content_digest") or ""),
            "source_group": str(item.get("source_group") or ""),
            "parent_version_id": parent_version,
            "root_version_id": root_version,
            "relation": relation,
        },
        "snapshot": snapshot,
        "origin": snapshot.get("origin"),
    }


def _disclosure_public_view(d: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "disclosure_id": str(d.get("disclosure_id") or ""),
        "pack_id": str(d.get("pack_id") or ""),
        "scope_type": str(d.get("scope_type") or ""),
        "scope_ref": d.get("scope_ref"),
        "reader_ids": list(d.get("reader_ids") or []),
        "item_ids": list(d.get("item_ids") or []),
        "base_pack_digest": str(d.get("base_pack_digest") or ""),
        "granted_by": str(d.get("granted_by") or ""),
        "granted_at": d.get("granted_at"),
    }


def _disclosure_owner_view(d: Mapping[str, Any]) -> dict[str, Any]:
    view = _disclosure_public_view(d)
    view["base_draft"] = dict(d.get("base_draft") or {})
    view["base_items"] = dict(d.get("base_items") or {})
    view["request_key"] = d.get("request_key")
    return view
