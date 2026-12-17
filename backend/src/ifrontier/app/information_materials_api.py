"""Working-paper routes (materials) for the information economy.

Split from :mod:`ifrontier.app.information_api` by responsibility so each
route module stays small.  All authorisation, visibility, versioning, event
writing and idempotency live in ``AttestationRegistry.submit_material`` /
``list_materials`` / ``get_material``; this module only binds the token actor,
the shared keyed-write transaction guard and the generic error mapping.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from ifrontier.app.information_support import (
    GENERIC_NOT_FOUND,
    MaterialSubmitRequest,
    attestation_ready as _attestation_ready,
    call_read,
    parse_model as _parse,
    prepare_read as _prepare_read,
    prepare_write as _prepare_write,
    raw_json_body,
    room_services,
    run_write,
)

router = APIRouter()


@router.get("/information/attestation/cases/{case_id}/materials")
async def list_case_materials(
    case_id: str, request: Request, include_content: bool = False
) -> dict[str, Any]:
    """List working papers the token observer may read (metadata by default).

    The service enforces case-reader and per-material visibility: a non-reader
    gets the same generic 404 as a missing case, and reviewer-only/private/
    revoked working papers never appear for an unauthorised observer.
    """
    actor = _prepare_read(request)
    if not _attestation_ready():
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND)
    attestation, _evidence = room_services()
    materials = call_read(
        lambda: attestation.list_materials(actor, case_id, include_content=include_content)
    )
    return {"items": materials}


@router.get("/information/attestation/materials/{material_id}")
async def get_attestation_material(material_id: str, request: Request) -> dict[str, Any]:
    """Read one working paper the token observer is authorised to see."""
    actor = _prepare_read(request)
    if not _attestation_ready():
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND)
    attestation, _evidence = room_services()
    material = call_read(lambda: attestation.get_material(actor, material_id))
    return {"material": material}


@router.post("/information/attestation/cases/{case_id}/materials")
async def submit_case_material(
    case_id: str, request: Request, raw: dict[str, Any] = Depends(raw_json_body)
) -> Any:
    """Submit one versioned working paper as the token actor (authorised submitter)."""
    actor = _prepare_write(request, raw)
    req = _parse(MaterialSubmitRequest, raw)

    def _run(now: Any, key: str) -> dict[str, Any]:
        attestation, _evidence = room_services()
        result = attestation.submit_material(
            case_id=case_id,
            actor_id=actor,
            title=req.title,
            text=req.text or "",
            content=req.content,
            visibility=req.visibility,
            authorized_readers=req.authorized_readers,
            replaces_material_id=req.replaces_material_id,
            request_key=key,
            now=now,
        )
        return {
            "material_id": result["material_id"],
            "status": result["status"],
            "material": result["material"],
            "idempotent": bool(result.get("idempotent")),
        }

    return run_write(
        request=request,
        actor=actor,
        endpoint=f"POST /information/attestation/cases/{case_id}/materials",
        payload=raw,
        required_schema=("attestation",),
        fn=_run,
    )


__all__ = ["router"]
