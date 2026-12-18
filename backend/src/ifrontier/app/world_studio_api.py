"""HTTP surface for the versioned world-template Studio backend.

These routes live under ``/world-studio`` and are additive: they can be mounted
next to the legacy ``/global/studio/news/*`` endpoints while the lead wires
those legacy routes to the same service functions.  Runtime integration points
for other agents:

* ``GET  /world-studio/rooms/{room_id}/snapshot`` -- frozen template version.
* ``GET  /world-studio/rooms/{room_id}/lifecycle`` -- explicit card stages.
* ``GET  /world-studio/rooms/{room_id}/prewritten-variants`` -- prewritten text
  candidates (``phase='prewritten'``; never runtime versions).
* ``GET  /world-studio/rooms/{room_id}/store`` -- store config pinned in the
  room snapshot.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ifrontier.services import world_template as store
from ifrontier.services import world_template_room as room_store
from ifrontier.services import world_template_templates as template_store
from ifrontier.services.world_template_common import (
    WorldPackageError,
    WorldScenarioConflictError,
    WorldTemplateError,
    WorldTemplateNotFoundError,
)
from ifrontier.services.world_template_package import validate_world_package


router = APIRouter(prefix="/world-studio", tags=["world-studio"])


def _assert_actor(actor_id: Optional[str]) -> str:
    actor = str(actor_id or "").strip()
    if actor == "author" or actor == "system" or actor.startswith("gm:"):
        return actor
    raise HTTPException(status_code=403, detail="studio access restricted")


def _raise_http(exc: Exception) -> None:
    if isinstance(exc, WorldPackageError):
        raise HTTPException(
            status_code=422,
            detail={"code": "world_package_invalid", "message": str(exc), "report": exc.report},
        ) from exc
    if isinstance(exc, WorldScenarioConflictError):
        raise HTTPException(
            status_code=409,
            detail={"code": "conflict", "message": str(exc), "report": getattr(exc, "report", None)},
        ) from exc
    if isinstance(exc, WorldTemplateNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, WorldTemplateError):
        raise HTTPException(
            status_code=400,
            detail={"code": "world_template_error", "message": str(exc), "report": getattr(exc, "report", None)},
        ) from exc
    if isinstance(exc, ValueError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    raise exc


class WorldPackageBody(BaseModel):
    actor_id: str = "author"
    package: Dict[str, Any]
    on_conflict: str = "replace"


class WorldPackageValidateBody(BaseModel):
    package: Dict[str, Any]


class TemplateDraftBody(BaseModel):
    actor_id: str = "author"
    package: Dict[str, Any]
    name: Optional[str] = None
    description: Optional[str] = None


class TemplatePublishBody(BaseModel):
    actor_id: str = "author"
    note: str = ""
    package: Optional[Dict[str, Any]] = None


class TemplateImportBody(BaseModel):
    actor_id: str = "author"
    package: Dict[str, Any]
    template_id: Optional[str] = None
    publish: bool = False
    on_conflict: str = "replace"
    name: Optional[str] = None
    description: Optional[str] = None
    note: str = ""


class ScenarioMetadataBody(BaseModel):
    actor_id: str = "author"
    metadata: Optional[Dict[str, Any]] = None
    extensions: Optional[Dict[str, Any]] = None


class RoomTemplateBody(BaseModel):
    actor_id: str = "author"
    scenario_id: Optional[str] = None
    template_id: Optional[str] = None
    template_version: Optional[int] = None
    package: Optional[Dict[str, Any]] = None
    time_base: Optional[Any] = None
    rebase: bool = False


# ---------------------------------------------------------------------------
# Package validation / scenario authoring
# ---------------------------------------------------------------------------


@router.post("/packages/validate")
async def validate_package(body: WorldPackageValidateBody) -> Dict[str, Any]:
    report = validate_world_package(body.package)
    return {
        "ok": report["ok"],
        "errors": report.get("errors") or [],
        "warnings": report.get("warnings") or [],
    }


@router.get("/scenarios/{scenario_id}/package")
async def export_scenario_package(scenario_id: str) -> Dict[str, Any]:
    try:
        return store.export_scenario_package(scenario_id)
    except Exception as exc:  # noqa: BLE001 - mapped to readable HTTP errors
        _raise_http(exc)
        raise


@router.post("/scenarios/{scenario_id}/package")
async def import_scenario_package(scenario_id: str, body: WorldPackageBody) -> Dict[str, Any]:
    _assert_actor(body.actor_id)
    try:
        return store.import_scenario_package(
            scenario_id,
            body.package,
            actor_id=body.actor_id,
            on_conflict=body.on_conflict,
        )
    except Exception as exc:  # noqa: BLE001
        _raise_http(exc)
        raise


@router.delete("/scenarios/{scenario_id}")
async def delete_scenario(scenario_id: str) -> Dict[str, Any]:
    return store.delete_scenario(scenario_id)


@router.get("/scenarios/{scenario_id}/meta")
async def get_scenario_meta(scenario_id: str) -> Dict[str, Any]:
    return store.get_scenario_meta(scenario_id)


@router.put("/scenarios/{scenario_id}/metadata")
async def update_scenario_metadata(scenario_id: str, body: ScenarioMetadataBody) -> Dict[str, Any]:
    _assert_actor(body.actor_id)
    try:
        return store.update_scenario_metadata(
            scenario_id,
            metadata=body.metadata,
            extensions=body.extensions,
        )
    except Exception as exc:  # noqa: BLE001
        _raise_http(exc)
        raise


# ---------------------------------------------------------------------------
# Template drafts and published versions
# ---------------------------------------------------------------------------


@router.get("/templates")
async def list_templates() -> Dict[str, Any]:
    return {"templates": template_store.list_templates()}


@router.post("/templates/import")
async def import_template(body: TemplateImportBody) -> Dict[str, Any]:
    _assert_actor(body.actor_id)
    try:
        return template_store.import_template_package(
            body.package,
            template_id=body.template_id,
            actor_id=body.actor_id,
            publish=body.publish,
            on_conflict=body.on_conflict,
            name=body.name,
            description=body.description,
            note=body.note,
        )
    except Exception as exc:  # noqa: BLE001
        _raise_http(exc)
        raise


@router.get("/templates/{template_id}")
async def get_template(template_id: str) -> Dict[str, Any]:
    try:
        return template_store.get_template(template_id)
    except Exception as exc:  # noqa: BLE001
        _raise_http(exc)
        raise


@router.put("/templates/{template_id}/draft")
async def save_template_draft(template_id: str, body: TemplateDraftBody) -> Dict[str, Any]:
    _assert_actor(body.actor_id)
    try:
        return template_store.save_template_draft(
            template_id,
            body.package,
            actor_id=body.actor_id,
            name=body.name,
            description=body.description,
        )
    except Exception as exc:  # noqa: BLE001
        _raise_http(exc)
        raise


@router.post("/templates/{template_id}/publish")
async def publish_template(template_id: str, body: TemplatePublishBody) -> Dict[str, Any]:
    _assert_actor(body.actor_id)
    try:
        return template_store.publish_template_version(
            template_id,
            actor_id=body.actor_id,
            note=body.note,
            package=body.package,
        )
    except Exception as exc:  # noqa: BLE001
        _raise_http(exc)
        raise


@router.get("/templates/{template_id}/versions")
async def list_template_versions(template_id: str) -> Dict[str, Any]:
    return {
        "template_id": template_id,
        "versions": template_store.list_template_versions(template_id),
    }


@router.get("/templates/{template_id}/export")
async def export_template(
    template_id: str,
    version: Optional[int] = None,
    scope: str = "published",
) -> Dict[str, Any]:
    try:
        return template_store.export_template_package(
            template_id, version=version, scope=scope
        )
    except Exception as exc:  # noqa: BLE001
        _raise_http(exc)
        raise


# ---------------------------------------------------------------------------
# Room snapshot / lifecycle / prewritten candidates
# ---------------------------------------------------------------------------


@router.get("/rooms/{room_id}/snapshot")
async def get_room_snapshot(room_id: str) -> Dict[str, Any]:
    snapshot = room_store.get_room_snapshot(room_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="room has no world-template snapshot")
    return {
        "room_id": room_id,
        "snapshot": snapshot,
        "narrative": room_store.get_room_narrative_meta(room_id),
    }


@router.get("/rooms/{room_id}/lifecycle")
async def get_room_lifecycle(room_id: str) -> Dict[str, Any]:
    return room_store.get_room_card_lifecycle(room_id)


@router.get("/rooms/{room_id}/prewritten-variants")
async def get_room_prewritten_variants(
    room_id: str, card_id: Optional[str] = None
) -> Dict[str, Any]:
    variants = room_store.list_room_prewritten_variants(room_id, card_id=card_id)
    return {
        "room_id": room_id,
        "phase": "prewritten",
        "source": "template",
        "variants": variants,
    }


@router.get("/rooms/{room_id}/store")
async def get_room_store(room_id: str) -> Dict[str, Any]:
    items = room_store.get_room_store_items(room_id)
    return {
        "room_id": room_id,
        "source": "snapshot" if items is not None else "none",
        "store_items": items,
    }


@router.post("/rooms/{room_id}/template")
async def prepare_room_template(room_id: str, body: RoomTemplateBody) -> Dict[str, Any]:
    _assert_actor(body.actor_id)
    try:
        return room_store.prepare_room_world_template(
            room_id,
            scenario_id=body.scenario_id,
            template_id=body.template_id,
            template_version=body.template_version,
            package=body.package,
            time_base=body.time_base,
            actor_id=body.actor_id,
            rebase=body.rebase,
        )
    except Exception as exc:  # noqa: BLE001
        _raise_http(exc)
        raise


@router.post("/rooms/{room_id}/reload")
async def reload_room_template(room_id: str, body: RoomTemplateBody) -> Dict[str, Any]:
    _assert_actor(body.actor_id)
    try:
        return room_store.reload_room_world_template(
            room_id,
            scenario_id=body.scenario_id,
            template_id=body.template_id,
            template_version=body.template_version,
            package=body.package,
            time_base=body.time_base,
            actor_id=body.actor_id,
            rebase=body.rebase,
        )
    except Exception as exc:  # noqa: BLE001
        _raise_http(exc)
        raise


__all__ = ["router"]
