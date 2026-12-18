"""Draft and immutable published world-template versions.

Published versions are append-only rows in ``world_template_versions``; the
``world_templates`` row only tracks the current version pointer and the
mutable draft.  Saving a draft never changes any published version.
"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional

from ifrontier.infra.sqlite.world_template import (
    global_connection as _global_connection,
    immediate_transaction,
    json_dumps,
    json_obj as _json_obj,
    utc_now_iso,
)
from ifrontier.services.world_template_common import (
    WorldScenarioConflictError,
    WorldTemplateError,
    WorldTemplateNotFoundError,
    package_content_hash,
)
from ifrontier.services.world_template_package import normalize_world_package


# ---------------------------------------------------------------------------
# Template drafts and immutable published versions
# ---------------------------------------------------------------------------


def _row_to_dict(row: Any) -> Dict[str, Any]:
    if row is None:
        return {}
    return dict(row)


def _template_summary(row: Dict[str, Any]) -> Dict[str, Any]:
    current_version = int(row.get("current_version") or 0)
    published_hash = None
    if current_version > 0:
        # The caller may have loaded it separately; keep this helper cheap.
        published_hash = None
    draft_hash = row.get("draft_hash")
    return {
        "template_id": row.get("template_id"),
        "name": row.get("name") or row.get("template_id"),
        "description": row.get("description") or "",
        "status": "published" if current_version > 0 else "draft",
        "current_version": current_version,
        "has_draft": bool(row.get("draft_json")),
        "draft_hash": draft_hash,
        "draft_updated_at": row.get("draft_updated_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "metadata": _json_obj(row.get("metadata_json"), {}),
    }


def _template_lifecycle(c: sqlite3.Connection, row: Dict[str, Any]) -> Dict[str, Any]:
    current_version = int(row.get("current_version") or 0)
    published_hash = None
    if current_version > 0:
        vrow = c.execute(
            "SELECT package_hash FROM world_template_versions WHERE template_id = ? AND version = ?",
            (row["template_id"], current_version),
        ).fetchone()
        published_hash = vrow["package_hash"] if vrow is not None else None
    draft_hash = row.get("draft_hash")
    return {
        "status": "published" if current_version > 0 else "draft",
        "current_version": current_version,
        "draft_present": bool(row.get("draft_json")),
        "draft_hash": draft_hash,
        "published_hash": published_hash,
        "has_unpublished_draft": bool(draft_hash and published_hash and draft_hash != published_hash),
    }


def list_templates(*, conn: Optional[sqlite3.Connection] = None) -> List[Dict[str, Any]]:
    with _global_connection(conn) as c:
        rows = [
            dict(r)
            for r in c.execute("SELECT * FROM world_templates ORDER BY updated_at DESC, template_id ASC").fetchall()
        ]
        return [_template_summary(r) for r in rows]


def get_template(template_id: str, *, conn: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
    with _global_connection(conn) as c:
        row = c.execute("SELECT * FROM world_templates WHERE template_id = ? LIMIT 1", (template_id,)).fetchone()
        if row is None:
            raise WorldTemplateNotFoundError(f"template {template_id!r} not found")
        data = dict(row)
        versions = [
            {
                "version": int(v["version"]),
                "package_hash": v["package_hash"],
                "note": dict(v).get("note") or "",
                "actor_id": dict(v).get("actor_id"),
                "created_at": dict(v).get("created_at"),
            }
            for v in c.execute(
                "SELECT version, package_hash, note, actor_id, created_at FROM world_template_versions WHERE template_id = ? ORDER BY version ASC",
                (template_id,),
            ).fetchall()
        ]
        summary = _template_summary(data)
        summary["lifecycle"] = _template_lifecycle(c, data)
        summary["versions"] = versions
        summary["draft"] = _json_obj(data.get("draft_json"), None)
        return summary


def save_template_draft(
    template_id: str,
    package: Any,
    *,
    actor_id: str = "author",
    name: Optional[str] = None,
    description: Optional[str] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """Validate and store a draft revision without touching published versions."""

    if not isinstance(template_id, str) or not template_id.strip():
        raise ValueError("template_id is required")
    template_id = template_id.strip()
    normalized = normalize_world_package(package)
    template = dict(normalized.get("template") or {})
    template["template_id"] = template_id
    if template.get("version") is not None:
        # Draft version is not a published version marker.
        template["draft_source_version"] = template.pop("version")
    template.setdefault("version", None)
    normalized["template"] = template
    draft_hash = package_content_hash(normalized)
    draft_json = json_dumps(normalized)
    resolved_name = name or template.get("name") or template_id
    resolved_description = description if description is not None else (template.get("description") or "")

    with _global_connection(conn) as c:
        existing = _row_to_dict(
            c.execute("SELECT * FROM world_templates WHERE template_id = ? LIMIT 1", (template_id,)).fetchone()
        )
        if existing and existing.get("draft_hash") == draft_hash and existing.get("draft_json") == draft_json:
            return {
                "ok": True,
                "action": "unchanged",
                "template_id": template_id,
                "draft_hash": draft_hash,
                "current_version": int(existing.get("current_version") or 0),
                "lifecycle": _template_lifecycle(c, existing),
            }
        now = utc_now_iso()
        with immediate_transaction(c):
            if not existing:
                c.execute(
                    """
                    INSERT INTO world_templates (
                        template_id, name, description, status, metadata_json,
                        draft_json, draft_hash, draft_updated_at, current_version,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, 'draft', ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        template_id,
                        resolved_name,
                        resolved_description,
                        json_dumps(normalized.get("metadata") or {}),
                        draft_json,
                        draft_hash,
                        now,
                        now,
                        now,
                    ),
                )
            else:
                current_version = int(existing.get("current_version") or 0)
                c.execute(
                    """
                    UPDATE world_templates
                    SET name = ?, description = ?, status = ?, metadata_json = ?,
                        draft_json = ?, draft_hash = ?, draft_updated_at = ?, updated_at = ?
                    WHERE template_id = ?
                    """,
                    (
                        resolved_name or existing.get("name") or template_id,
                        resolved_description if description is not None else (existing.get("description") or ""),
                        "published" if current_version > 0 else "draft",
                        json_dumps(normalized.get("metadata") or {}),
                        draft_json,
                        draft_hash,
                        now,
                        now,
                        template_id,
                    ),
                )
        row = _row_to_dict(
            c.execute("SELECT * FROM world_templates WHERE template_id = ? LIMIT 1", (template_id,)).fetchone()
        )
        return {
            "ok": True,
            "action": "draft_saved",
            "template_id": template_id,
            "draft_hash": draft_hash,
            "current_version": int(row.get("current_version") or 0),
            "lifecycle": _template_lifecycle(c, row),
        }


def publish_template_version(
    template_id: str,
    *,
    actor_id: str = "author",
    note: str = "",
    package: Any = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """Publish the current draft (or ``package``) as the next immutable version."""

    if not isinstance(template_id, str) or not template_id.strip():
        raise ValueError("template_id is required")
    template_id = template_id.strip()
    with _global_connection(conn) as c:
        if package is not None:
            save_template_draft(template_id, package, actor_id=actor_id, conn=c)
        row = _row_to_dict(
            c.execute("SELECT * FROM world_templates WHERE template_id = ? LIMIT 1", (template_id,)).fetchone()
        )
        if not row:
            raise WorldTemplateNotFoundError(f"template {template_id!r} not found")
        if not row.get("draft_json"):
            raise WorldTemplateError(
                f"template {template_id!r} has no draft to publish",
                report={
                    "ok": False,
                    "errors": [{"code": "NO_DRAFT", "path": "draft", "message": "template has no draft", "severity": "error"}],
                    "warnings": [],
                },
            )
        draft = _json_obj(row["draft_json"], None)
        if not isinstance(draft, dict):
            raise WorldTemplateError(f"template {template_id!r} draft is corrupted")
        normalized = normalize_world_package(draft)
        content_hash = package_content_hash(normalized)
        latest = c.execute(
            "SELECT version, package_hash FROM world_template_versions WHERE template_id = ? ORDER BY version DESC LIMIT 1",
            (template_id,),
        ).fetchone()
        if latest is not None and latest["package_hash"] == content_hash:
            return {
                "ok": True,
                "action": "unchanged",
                "template_id": template_id,
                "version": int(latest["version"]),
                "package_hash": content_hash,
                "lifecycle": _template_lifecycle(c, row),
            }
        next_version = int(latest["version"]) + 1 if latest is not None else 1
        template = dict(normalized.get("template") or {})
        template["template_id"] = template_id
        template["version"] = next_version
        template["published_at"] = utc_now_iso()
        normalized["template"] = template
        now = utc_now_iso()
        package_json = json_dumps(normalized)
        with immediate_transaction(c):
            c.execute(
                """
                INSERT INTO world_template_versions (
                    template_id, version, package_json, package_hash, note, actor_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (template_id, next_version, package_json, content_hash, note or "", actor_id, now),
            )
            c.execute(
                """
                UPDATE world_templates
                SET current_version = ?, status = 'published', draft_json = ?, draft_hash = ?,
                    draft_updated_at = ?, updated_at = ?
                WHERE template_id = ?
                """,
                (next_version, package_json, content_hash, now, now, template_id),
            )
        row = _row_to_dict(
            c.execute("SELECT * FROM world_templates WHERE template_id = ? LIMIT 1", (template_id,)).fetchone()
        )
        return {
            "ok": True,
            "action": "published",
            "template_id": template_id,
            "version": next_version,
            "package_hash": content_hash,
            "lifecycle": _template_lifecycle(c, row),
        }


def list_template_versions(
    template_id: str, *, conn: Optional[sqlite3.Connection] = None
) -> List[Dict[str, Any]]:
    with _global_connection(conn) as c:
        rows = c.execute(
            "SELECT version, package_hash, note, actor_id, created_at FROM world_template_versions WHERE template_id = ? ORDER BY version ASC",
            (template_id,),
        ).fetchall()
        return [
            {
                "version": int(r["version"]),
                "package_hash": r["package_hash"],
                "note": dict(r).get("note") or "",
                "actor_id": dict(r).get("actor_id"),
                "created_at": dict(r).get("created_at"),
            }
            for r in rows
        ]


def export_template_package(
    template_id: str,
    *,
    version: Optional[int] = None,
    scope: str = "published",
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """Export one draft or immutable published template version as a package."""

    scope = str(scope or "published").strip().lower()
    if scope not in {"published", "draft"}:
        raise ValueError("scope must be published or draft")
    with _global_connection(conn) as c:
        row = _row_to_dict(
            c.execute("SELECT * FROM world_templates WHERE template_id = ? LIMIT 1", (template_id,)).fetchone()
        )
        if not row:
            raise WorldTemplateNotFoundError(f"template {template_id!r} not found")
        current_version = int(row.get("current_version") or 0)
        if version is None and scope == "published":
            if current_version <= 0:
                raise WorldTemplateNotFoundError(f"template {template_id!r} has no published version")
            version = current_version
        if version is not None:
            vrow = c.execute(
                "SELECT * FROM world_template_versions WHERE template_id = ? AND version = ? LIMIT 1",
                (template_id, int(version)),
            ).fetchone()
            if vrow is None:
                raise WorldTemplateNotFoundError(
                    f"template {template_id!r} version {version} not found"
                )
            package = _json_obj(vrow["package_json"], None)
            if not isinstance(package, dict):
                raise WorldTemplateError(f"template {template_id!r} version {version} is corrupted")
            template = dict(package.get("template") or {})
            template["template_id"] = template_id
            template["version"] = int(version)
            package["template"] = template
            return package
        # Draft export.
        package = _json_obj(row.get("draft_json"), None)
        if not isinstance(package, dict):
            raise WorldTemplateNotFoundError(f"template {template_id!r} has no draft")
        template = dict(package.get("template") or {})
        template["template_id"] = template_id
        template["version"] = None
        template["draft"] = True
        template["draft_hash"] = row.get("draft_hash")
        package["template"] = template
        return package


def import_template_package(
    package: Any,
    *,
    template_id: Optional[str] = None,
    actor_id: str = "author",
    publish: bool = False,
    on_conflict: str = "replace",
    name: Optional[str] = None,
    description: Optional[str] = None,
    note: str = "",
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """Import a package as a draft template (optionally publishing a version)."""

    normalized = normalize_world_package(package)
    content_hash = package_content_hash(normalized)
    template = dict(normalized.get("template") or {})
    target_id = (template_id or template.get("template_id") or "").strip()
    if not target_id:
        target_id = "tpl_" + content_hash[:12]
    on_conflict = str(on_conflict or "replace").strip().lower()
    if on_conflict not in {"replace", "skip", "error", "reject"}:
        raise ValueError("on_conflict must be replace, skip or error")

    with _global_connection(conn) as c:
        existing = _row_to_dict(
            c.execute("SELECT * FROM world_templates WHERE template_id = ? LIMIT 1", (target_id,)).fetchone()
        )
        if existing:
            lifecycle = _template_lifecycle(c, existing)
            same_draft = existing.get("draft_hash") == content_hash
            already_published = lifecycle.get("published_hash") == content_hash
            if on_conflict in {"error", "reject"} and not (same_draft or already_published):
                raise WorldScenarioConflictError(
                    f"template {target_id!r} already exists with different content",
                    report={
                        "ok": False,
                        "errors": [
                            {
                                "code": "TEMPLATE_CONFLICT",
                                "path": "template_id",
                                "message": f"template {target_id!r} already exists",
                                "severity": "error",
                            }
                        ],
                        "warnings": [],
                    },
                )
            if on_conflict == "skip" and not (same_draft or already_published):
                return {
                    "ok": True,
                    "action": "skipped",
                    "template_id": target_id,
                    "package_hash": content_hash,
                    "lifecycle": lifecycle,
                }
        if publish:
            # Publish flow already handles draft replacement; avoid an extra
            # "created" action.
            if not existing:
                save_template_draft(
                    target_id,
                    normalized,
                    actor_id=actor_id,
                    name=name,
                    description=description,
                    conn=c,
                )
                pub = publish_template_version(target_id, actor_id=actor_id, note=note, conn=c)
                return {
                    "ok": True,
                    "action": "published",
                    "template_id": target_id,
                    "version": pub.get("version"),
                    "package_hash": content_hash,
                    "lifecycle": pub.get("lifecycle"),
                }
            # Existing template: compare draft/published content.
            lifecycle = _template_lifecycle(c, existing)
            if lifecycle.get("published_hash") == content_hash and not lifecycle.get("has_unpublished_draft"):
                return {
                    "ok": True,
                    "action": "unchanged",
                    "template_id": target_id,
                    "version": lifecycle.get("current_version"),
                    "package_hash": content_hash,
                    "lifecycle": lifecycle,
                }
            save_template_draft(
                target_id,
                normalized,
                actor_id=actor_id,
                name=name,
                description=description,
                conn=c,
            )
            pub = publish_template_version(target_id, actor_id=actor_id, note=note, conn=c)
            return {
                "ok": True,
                "action": pub.get("action") if pub.get("action") == "unchanged" else "published",
                "template_id": target_id,
                "version": pub.get("version"),
                "package_hash": content_hash,
                "lifecycle": pub.get("lifecycle"),
            }
        saved = save_template_draft(
            target_id,
            normalized,
            actor_id=actor_id,
            name=name,
            description=description,
            conn=c,
        )
        action = "created" if not existing else ("unchanged" if saved.get("action") == "unchanged" else "replaced")
        return {
            "ok": True,
            "action": action,
            "template_id": target_id,
            "package_hash": content_hash,
            "lifecycle": saved.get("lifecycle"),
        }



__all__ = [
    "export_template_package",
    "get_template",
    "import_template_package",
    "list_template_versions",
    "list_templates",
    "publish_template_version",
    "save_template_draft",
]
