"""Minimal player-facing application routes for the information economy.

Design reference: 设计 23 §3, 设计 18 E01.  This module is a thin HTTP layer:
all state, fees, bonds, deposits, disclosures, review rulings and credit views
are owned by the existing services.  The handler rules are:

* every route requires a valid room-bound player session token; the acting
  player is always the token subject (never a body/query identity);
* write routes require a stable ``request_key`` (body) or ``Idempotency-Key``
  header and execute inside the shared idempotency guard + one DB transaction;
* reads use the room economic clock only (no client ``as_of``/``now``);
* service instances come from the RoomEngine when available so HTTP writes and
  the production scheduling tick share one service/adapter pair;
* errors are generic: unauthorised and missing targets are indistinguishable,
  and no traceback, path or private content is returned.

Deliberately absent: any route that ticks the scheduler, advances time,
submits a ruling/conclusion, or lets a player act as the default agency.
"""
from __future__ import annotations

import hashlib
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ifrontier.app.information_support import (
    AttestationAcceptRequest,
    AttestationRequestCreate,
    AttestationRespondRequest,
    ChallengeCreateRequest,
    EvidenceDeclarationRequest,
    EvidenceDiscloseRequest,
    EvidencePackCreateRequest,
    EvidencePackSubmitRequest,
    EvidenceReferenceRequest,
    GENERIC_NOT_FOUND,
    MaterialSubmitRequest,
    ServiceRegisterRequest,
    _CHALLENGE_FORBIDDEN_KEYS,
    _FORBIDDEN_WRITE_KEYS,
    _SERVICE_FORBIDDEN_KEYS,
    attestation_ready as _attestation_ready,
    call_read,
    contract_bindings as _contract_bindings,
    is_default_npc_service as _is_default_npc_service,
    is_not_initialized_result,
    map_exception,
    news_evidence_ready as _news_evidence_ready,
    not_initialized_payload as _not_initialized_payload,
    parse_model as _parse,
    prepare_read as _prepare_read,
    prepare_write as _prepare_write,
    raise_for_evidence_result,
    raw_json_body,
    room_services,
    run_write,
)
from ifrontier.infra.sqlite.schema_guard import SchemaNotInitializedError
from ifrontier.services import attestation_reference
from ifrontier.services import attestation_world
from ifrontier.services.attestation_registry import AttestationValidationError
from ifrontier.services.credit_history import CreditHistoryService
from ifrontier.services.game_time import parse_time_utc

router = APIRouter()

# ---------------------------------------------------------------------------
# Attestation services (read-only listing + player agency registration)
# ---------------------------------------------------------------------------


@router.get("/information/attestation/services")
async def list_attestation_services(request: Request) -> dict[str, Any]:
    _actor = _prepare_read(request)
    if not _attestation_ready():
        # Old/unmigrated room: read-only refusal, never create schema or the
        # default agency.  Report the same not-initialized state used by the
        # rest of the information read model.
        return {"items": [], "initialization": attestation_world.world_status()}
    attestation, _evidence = room_services()
    try:
        items = attestation.list_services()
    except SchemaNotInitializedError:
        # Old/unmigrated room: read-only refusal, never create schema or the
        # default agency.  Report the same not-initialized state used by the
        # rest of the information read model.
        status = attestation_world.world_status()
        return {"items": [], "initialization": status}
    except Exception as exc:  # noqa: BLE001 - mapped generically
        raise map_exception(exc) from exc
    return {"items": items}


@router.get("/information/attestation/services/{service_id}")
async def get_attestation_service(service_id: str, request: Request) -> dict[str, Any]:
    _actor = _prepare_read(request)
    if not _attestation_ready():
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND)
    attestation, _evidence = room_services()
    try:
        service = attestation.get_service(service_id)
    except SchemaNotInitializedError as exc:
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND) from exc
    except Exception as exc:  # noqa: BLE001
        raise map_exception(exc) from exc
    return {"service": service}


@router.post("/information/attestation/services")
async def register_attestation_service(
    request: Request, raw: dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = _prepare_write(request, raw, extra_forbidden=_SERVICE_FORBIDDEN_KEYS)
    req = _parse(ServiceRegisterRequest, raw)

    def _run(now: Any, key: str) -> dict[str, Any]:
        attestation, _evidence = room_services()
        result = attestation.register_service(
            operator_id=actor,
            service_id=req.service_id,
            display_name=req.display_name,
            pricing=req.pricing,
            capabilities=req.capabilities,
            domains=req.domains,
            liability_limit=req.liability_limit,
            reviewer_service_id=req.reviewer_service_id,
            terms=req.terms,
            metadata=req.metadata,
            now=now,
        )
        return {"service": result["service"], "idempotent": bool(result.get("idempotent"))}

    return run_write(
        request=request,
        actor=actor,
        endpoint="POST /information/attestation/services",
        payload=raw,
        required_schema=("attestation",),
        fn=_run,
    )


# ---------------------------------------------------------------------------
# Quote -> offer -> case
# ---------------------------------------------------------------------------


@router.post("/information/attestation/requests")
async def create_attestation_request(
    request: Request, raw: dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = _prepare_write(request, raw)
    req = _parse(AttestationRequestCreate, raw)

    def _run(now: Any, key: str) -> dict[str, Any]:
        attestation, _evidence = room_services()
        service = attestation.get_service(req.service_id)
        created = attestation.request_quote(
            actor_id=actor,
            service_id=req.service_id,
            request=req.request,
            request_key=key,
            now=now,
        )
        quote_id = str(created["quote_id"])
        status = str(created["status"])
        quote_view = created["quote"]
        auto_accept: dict[str, Any] | None = None
        if _is_default_npc_service(service) and status == "REQUESTED":
            # Deterministic NPC operator: accept the client's own request with
            # the real service operator identity.  No player token is involved
            # and no model is called.  Any failure (e.g. real bond capacity)
            # rolls the whole transaction back, including the quote.
            offered = attestation.respond_to_request(
                quote_id=quote_id,
                actor_id=service["service_id"],
                decision="ACCEPT",
                now=now,
            )
            status = str(offered["status"])
            quote_view = offered["quote"]
            auto_accept = {
                "operator_id": service["service_id"],
                "decision": "ACCEPT",
                "status": status,
                "degraded": bool(offered.get("degraded")),
                "idempotent": bool(offered.get("idempotent")),
            }
        elif _is_default_npc_service(service) and status in {"OFFERED", "ACCEPTED"}:
            # Same business request_key replayed after the automatic offer.
            auto_accept = {
                "operator_id": service["service_id"],
                "decision": "ACCEPT",
                "status": status,
                "degraded": False,
                "idempotent": True,
            }
        return {
            "quote_id": quote_id,
            "status": status,
            "quote": quote_view,
            "auto_accepted": auto_accept is not None,
            "auto_accept": auto_accept,
            "idempotent": bool(created.get("idempotent")),
        }

    return run_write(
        request=request,
        actor=actor,
        endpoint="POST /information/attestation/requests",
        payload=raw,
        required_schema=("attestation",),
        fn=_run,
    )


@router.post("/information/attestation/requests/{quote_id}/respond")
async def respond_to_attestation_request(
    quote_id: str, request: Request, raw: dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = _prepare_write(request, raw)
    req = _parse(AttestationRespondRequest, raw)

    def _run(now: Any, _key: str) -> dict[str, Any]:
        attestation, _evidence = room_services()
        result = attestation.respond_to_request(
            quote_id=quote_id,
            actor_id=actor,
            decision=req.decision,
            note=req.note or "",
            counter_terms=req.counter_terms,
            now=now,
        )
        return {
            "quote_id": result["quote_id"],
            "status": result["status"],
            "quote": result["quote"],
            "idempotent": bool(result.get("idempotent")),
            "degraded": bool(result.get("degraded")),
        }

    return run_write(
        request=request,
        actor=actor,
        endpoint=f"POST /information/attestation/requests/{quote_id}/respond",
        payload=raw,
        required_schema=("attestation",),
        fn=_run,
    )


@router.post("/information/attestation/requests/{quote_id}/accept")
async def accept_attestation_quote(
    quote_id: str, request: Request, raw: dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = _prepare_write(request, raw)
    _req = _parse(AttestationAcceptRequest, raw)

    def _run(now: Any, _key: str) -> dict[str, Any]:
        attestation, _evidence = room_services()
        result = attestation.accept_quote(quote_id=quote_id, actor_id=actor, now=now)
        return {
            "case_id": result["case_id"],
            "quote_id": result["quote_id"],
            "status": result["status"],
            "case": result.get("case"),
            "idempotent": bool(result.get("idempotent")),
        }

    return run_write(
        request=request,
        actor=actor,
        endpoint=f"POST /information/attestation/requests/{quote_id}/accept",
        payload=raw,
        required_schema=("attestation",),
        fn=_run,
    )


@router.get("/information/attestation/quotes/{quote_id}")
async def get_attestation_quote(quote_id: str, request: Request) -> dict[str, Any]:
    actor = _prepare_read(request)
    if not _attestation_ready():
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND)
    attestation, _evidence = room_services()
    quote = call_read(lambda: attestation.get_quote(observer_id=actor, quote_id=quote_id))
    return {"quote": quote}


# ---------------------------------------------------------------------------
# Case / statement / challenge reads (review progress lives on the challenge)
# ---------------------------------------------------------------------------


@router.get("/information/attestation/cases/{case_id}")
async def get_attestation_case(case_id: str, request: Request) -> dict[str, Any]:
    actor = _prepare_read(request)
    if not _attestation_ready():
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND)
    attestation, _evidence = room_services()
    case = call_read(lambda: attestation.get_case(actor, case_id))
    return {"case": case}


@router.get("/information/attestation/cases/{case_id}/claims")
async def list_case_claims(case_id: str, request: Request) -> dict[str, Any]:
    actor = _prepare_read(request)
    if not _attestation_ready():
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND)
    attestation, _evidence = room_services()
    claims = call_read(lambda: attestation.list_claims(actor, case_id))
    return {"items": claims}


@router.get("/information/attestation/claims/{claim_id}")
async def get_attestation_claim(claim_id: str, request: Request) -> dict[str, Any]:
    actor = _prepare_read(request)
    if not _attestation_ready():
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND)
    attestation, _evidence = room_services()
    claim = call_read(lambda: attestation.get_claim(actor, claim_id))
    return {"claim": claim}


@router.get("/information/attestation/cases/{case_id}/challenges")
async def list_case_challenges(case_id: str, request: Request) -> dict[str, Any]:
    actor = _prepare_read(request)
    if not _attestation_ready():
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND)
    attestation, _evidence = room_services()
    challenges = call_read(lambda: attestation.list_challenges(actor, case_id))
    return {"items": challenges}


@router.get("/information/attestation/challenges/{challenge_id}")
async def get_attestation_challenge(challenge_id: str, request: Request) -> dict[str, Any]:
    actor = _prepare_read(request)
    if not _attestation_ready():
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND)
    attestation, _evidence = room_services()
    challenge = call_read(lambda: attestation.get_challenge(actor, challenge_id))
    return {"challenge": challenge}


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


@router.post("/information/attestation/cases/{case_id}/challenges")
async def create_attestation_challenge(
    case_id: str, request: Request, raw: dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = _prepare_write(
        request, raw, extra_forbidden=_CHALLENGE_FORBIDDEN_KEYS | frozenset({"material_ids"})
    )
    req = _parse(ChallengeCreateRequest, raw)
    if req.pack_id and req.materials is not None:
        raise HTTPException(status_code=400, detail="provide either pack_id or inline materials, not both")
    if req.item_ids is not None and not req.pack_id:
        raise HTTPException(status_code=400, detail="item_ids requires pack_id")
    if req.adapter_signals is not None and not req.pack_id:
        raise HTTPException(status_code=400, detail="adapter_signals requires pack_id")

    def _run(now: Any, key: str) -> dict[str, Any]:
        attestation, evidence = room_services()
        pack_submission: dict[str, Any] | None = None
        materials: list[dict[str, Any]] | None = req.materials
        if req.pack_id:
            # Derived, deterministic submission key: a retry of the same
            # challenge reuses the same pack submission; different challenges
            # carry different keys.  Both submit and challenge share this
            # transaction, so a failed challenge leaves no partial materials.
            digest = hashlib.sha256(
                f"{actor}\n{case_id}\n{key}".encode("utf-8")
            ).hexdigest()[:40]
            pack_submission = evidence.submit_pack_to_case(
                req.pack_id,
                case_id=case_id,
                actor_id=actor,
                item_ids=req.item_ids,
                adapter_signals=req.adapter_signals,
                request_key=f"challenge-pack:{digest}",
                now=now,
            )
            raise_for_evidence_result(pack_submission)
            spec = evidence.challenge_material_spec(
                req.pack_id, actor_id=actor, grounds=req.grounds, now=now
            )
            raise_for_evidence_result(spec)
            materials = [spec["material"]]
        filed = attestation.submit_challenge(
            case_id=case_id,
            challenger_id=actor,
            grounds=req.grounds,
            request_key=key,
            claim_id=req.claim_id,
            materials=materials,
            appeal_of=req.appeal_of,
            now=now,
        )
        response = dict(filed)
        response["pack_submission"] = pack_submission
        return response

    return run_write(
        request=request,
        actor=actor,
        endpoint=f"POST /information/attestation/cases/{case_id}/challenges",
        payload=raw,
        required_schema=("attestation", "news_evidence"),
        fn=_run,
    )


# ---------------------------------------------------------------------------
# Evidence: references, packs, holdings, declarations
# ---------------------------------------------------------------------------


@router.post("/information/evidence/reference")
async def reference_evidence(
    request: Request, raw: dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = _prepare_write(request, raw)
    req = _parse(EvidenceReferenceRequest, raw)
    kind = str(req.kind or "").strip().lower()
    if kind in {"claim", "attestation_claim"} and not _attestation_ready():
        return _not_initialized_payload("attestation")
    if kind == "declaration" and not _news_evidence_ready():
        return _not_initialized_payload("news_evidence")
    _attestation, evidence = room_services()
    try:
        if kind in {"variant", "news_variant"}:
            result = evidence.reference_variant(
                actor,
                variant_id=req.variant_id,
                card_id=req.card_id,
                delivery_id=req.delivery_id,
                source_group=req.source_group,
            )
        elif kind == "receipt":
            result = evidence.reference_receipt(
                actor,
                event_id=req.event_id,
                right_event_id=req.right_event_id,
                source_group=req.source_group,
            )
        elif kind in {"claim", "attestation_claim"}:
            result = evidence.reference_claim(
                actor, claim_id=req.claim_id or "", source_group=req.source_group
            )
        elif kind in {"chat_message", "chat"}:
            result = evidence.reference_chat_message(
                actor, message_id=req.message_id or "", source_group=req.source_group
            )
        elif kind == "declaration":
            result = evidence.reference_declaration(actor, declaration_id=req.declaration_id or "")
        else:
            raise HTTPException(status_code=400, detail="unsupported evidence kind")
    except HTTPException:
        raise
    except SchemaNotInitializedError as exc:
        return _not_initialized_payload(str(getattr(exc, "module", "") or "news_evidence"))
    except Exception as exc:  # noqa: BLE001 - mapped generically
        raise map_exception(exc) from exc
    if isinstance(result, dict) and is_not_initialized_result(result):
        # Old room: structured not-initialized payload, never a schema write.
        return result
    raise_for_evidence_result(result, readonly=True)
    return result


@router.post("/information/evidence/packs")
async def build_evidence_pack(
    request: Request, raw: dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = _prepare_write(request, raw)
    req = _parse(EvidencePackCreateRequest, raw)

    def _run(now: Any, key: str) -> dict[str, Any]:
        _attestation, evidence = room_services()
        result = evidence.build_pack(
            actor,
            items=req.items,
            purpose=req.purpose,
            case_id=req.case_id,
            contract_id=req.contract_id,
            dispute_ref=req.dispute_ref,
            title=req.title,
            summary=req.summary,
            request_key=key,
            metadata=req.metadata,
            now=now,
        )
        raise_for_evidence_result(result)
        return result

    return run_write(
        request=request,
        actor=actor,
        endpoint="POST /information/evidence/packs",
        payload=raw,
        required_schema=("news_evidence",),
        fn=_run,
    )


@router.get("/information/evidence/packs/mine")
async def list_my_evidence_packs(
    request: Request,
    purpose: str | None = None,
    kind: str | None = None,
    case_id: str | None = None,
    contract_id: str | None = None,
    source_group: str | None = None,
    version_id: str | None = None,
    permission_basis: str | None = None,
    permission: str | None = None,
    disclosure: str | None = None,
    since: str | None = None,
    until: str | None = None,
    assertion_only: bool | None = None,
    include_drafts: bool = True,
    include_content: bool = False,
    limit: int = 100,
) -> Any:
    actor = _prepare_read(request)
    if not _news_evidence_ready():
        return _not_initialized_payload("news_evidence")
    _attestation, evidence = room_services()
    try:
        result = evidence.list_my_evidence(
            actor,
            case_id=case_id,
            contract_id=contract_id,
            purpose=purpose,
            kind=kind,
            source_group=source_group,
            version_id=version_id,
            permission_basis=permission_basis,
            permission=permission,
            since=since,
            until=until,
            assertion_only=assertion_only,
            disclosure=disclosure,
            include_drafts=include_drafts,
            include_content=include_content,
            limit=limit,
        )
    except SchemaNotInitializedError as exc:
        return _not_initialized_payload(str(getattr(exc, "module", "") or "news_evidence"))
    except Exception as exc:  # noqa: BLE001
        raise map_exception(exc) from exc
    if isinstance(result, dict) and is_not_initialized_result(result):
        return result
    raise_for_evidence_result(result, readonly=True)
    return result


@router.get("/information/evidence/packs/{pack_id}")
async def get_evidence_pack(
    pack_id: str, request: Request, include_source_status: bool = False
) -> Any:
    actor = _prepare_read(request)
    if not _news_evidence_ready():
        return _not_initialized_payload("news_evidence")
    _attestation, evidence = room_services()
    try:
        result = evidence.get_pack(
            pack_id, actor, include_source_status=include_source_status
        )
    except SchemaNotInitializedError as exc:
        return _not_initialized_payload(str(getattr(exc, "module", "") or "news_evidence"))
    except Exception as exc:  # noqa: BLE001
        raise map_exception(exc) from exc
    if isinstance(result, dict) and is_not_initialized_result(result):
        return result
    raise_for_evidence_result(result, readonly=True)
    return result


@router.post("/information/evidence/packs/{pack_id}/submit")
async def submit_evidence_pack(
    pack_id: str, request: Request, raw: dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = _prepare_write(request, raw)
    req = _parse(EvidencePackSubmitRequest, raw)

    def _run(now: Any, key: str) -> dict[str, Any]:
        _attestation, evidence = room_services()
        result = evidence.submit_pack_to_case(
            pack_id,
            case_id=req.case_id,
            actor_id=actor,
            item_ids=req.item_ids,
            request_key=key,
            adapter_signals=req.adapter_signals,
            now=now,
        )
        raise_for_evidence_result(result)
        return result

    return run_write(
        request=request,
        actor=actor,
        endpoint=f"POST /information/evidence/packs/{pack_id}/submit",
        payload=raw,
        required_schema=("attestation", "news_evidence"),
        fn=_run,
    )


@router.post("/information/evidence/packs/{pack_id}/disclose")
async def disclose_evidence_pack(
    pack_id: str, request: Request, raw: dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = _prepare_write(request, raw)
    req = _parse(EvidenceDiscloseRequest, raw)

    def _run(now: Any, key: str) -> dict[str, Any]:
        _attestation, evidence = room_services()
        result = evidence.disclose(
            pack_id,
            actor_id=actor,
            scope_type=req.scope_type,
            scope_ref=req.scope_ref,
            item_ids=req.item_ids,
            reader_ids=req.reader_ids,
            request_key=key,
            now=now,
        )
        raise_for_evidence_result(result)
        return result

    return run_write(
        request=request,
        actor=actor,
        endpoint=f"POST /information/evidence/packs/{pack_id}/disclose",
        payload=raw,
        required_schema=("news_evidence",),
        fn=_run,
    )


@router.get("/information/evidence/holdings")
async def search_evidence_holdings(
    request: Request,
    basis: str | None = None,
    card_id: str | None = None,
    variant_id: str | None = None,
    source_group: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 100,
) -> Any:
    actor = _prepare_read(request)
    if not _news_evidence_ready():
        return _not_initialized_payload("news_evidence")
    _attestation, evidence = room_services()
    try:
        result = evidence.search_holdings(
            actor,
            basis=basis,
            card_id=card_id,
            variant_id=variant_id,
            source_group=source_group,
            since=since,
            until=until,
            limit=limit,
        )
    except SchemaNotInitializedError as exc:
        return _not_initialized_payload(str(getattr(exc, "module", "") or "news_evidence"))
    except Exception as exc:  # noqa: BLE001
        raise map_exception(exc) from exc
    raise_for_evidence_result(result, readonly=True)
    return result


@router.post("/information/evidence/declarations")
async def record_evidence_declaration(
    request: Request, raw: dict[str, Any] = Depends(raw_json_body)
) -> Any:
    actor = _prepare_write(request, raw)
    req = _parse(EvidenceDeclarationRequest, raw)

    def _run(now: Any, key: str) -> dict[str, Any]:
        _attestation, evidence = room_services()
        declared_at = req.declared_at
        if declared_at is not None:
            # ``declared_at`` is the declarant's own assertion timestamp, but
            # it can never be later than the trusted room clock.
            try:
                parsed = parse_time_utc(declared_at)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="declared_at must be an ISO-8601 timestamp") from exc
            if parsed > now:
                raise HTTPException(status_code=400, detail="declared_at cannot be in the future")
        result = evidence.declare(
            actor,
            text=req.text,
            declared_by=actor,
            declared_at=declared_at,
            subject_ref=req.subject_ref,
            source_ref=req.source_ref,
            request_key=key,
            now=now,
        )
        raise_for_evidence_result(result)
        return result

    return run_write(
        request=request,
        actor=actor,
        endpoint="POST /information/evidence/declarations",
        payload=raw,
        required_schema=("news_evidence",),
        fn=_run,
    )


# ---------------------------------------------------------------------------
# Credit history and guarantee disclosure (read-only, observer = token)
# ---------------------------------------------------------------------------


@router.get("/information/credit/{subject_id}/guarantees")
async def get_credit_guarantees(
    subject_id: str,
    request: Request,
    case_ids: list[str] | None = Query(None),
    case_id: list[str] | None = Query(None),
) -> Any:
    actor = _prepare_read(request)
    attestation, _evidence = room_services()
    service = CreditHistoryService(attestation=attestation)
    requested_cases: list[str] | None = None
    if "case_ids" in request.query_params or "case_id" in request.query_params:
        requested_cases = []
        for raw_item in list(case_ids or []) + list(case_id or []):
            for part in str(raw_item).split(","):
                text = part.strip()
                if text:
                    requested_cases.append(text)
    result = call_read(
        lambda: service.get_guarantee_disclosure(
            actor, subject_id, case_ids=requested_cases
        )
    )
    return result


@router.get("/information/credit/{subject_id}")
async def get_credit_history(
    subject_id: str,
    request: Request,
    limit: int = 100,
    cursor: str | None = None,
    offset: int = 0,
    scope: str = "AUTHORIZED",
) -> Any:
    actor = _prepare_read(request)
    attestation, _evidence = room_services()
    service = CreditHistoryService(attestation=attestation)
    result = call_read(
        lambda: service.get_credit_history(
            actor,
            subject_id,
            scope=scope,
            limit=limit,
            cursor=cursor,
            offset=offset,
        )
    )
    return result


# ---------------------------------------------------------------------------
# Contract -> attestation binding read (parties only; generic otherwise)
# ---------------------------------------------------------------------------


@router.get("/information/contracts/{contract_id}/attestation-bindings")
async def get_contract_attestation_bindings(
    contract_id: str, request: Request, binding_digest: str | None = None
) -> Any:
    actor = _prepare_read(request)
    if not _attestation_ready():
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND)
    bindings = _contract_bindings(contract_id)
    chosen: dict[str, Any] | None = None
    if binding_digest is not None:
        wanted = str(binding_digest).strip()
        for binding in bindings:
            if attestation_reference.binding_digest(binding) == wanted:
                chosen = binding
                break
        if chosen is None:
            # An explicitly requested binding digest that is not declared by a
            # readable contract is indistinguishable from a missing target.
            raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND)
    try:
        if chosen is not None:
            result = attestation_reference.resolve_contract_reference(actor, contract_id, chosen)
        else:
            try:
                result = attestation_reference.resolve_contract_reference(actor, contract_id)
            except AttestationValidationError as exc:
                # Readability has already been checked by resolve_contract_reference;
                # this only handles contracts with zero or several bindings.
                if "binding is required" not in str(exc):
                    raise
                if not bindings:
                    raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND) from exc
                if binding_digest is None:
                    raise HTTPException(
                        status_code=400,
                        detail="binding_digest is required when the contract declares multiple attestation bindings",
                    ) from exc
                raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise map_exception(exc) from exc
    if not isinstance(result, dict) or result.get("generic"):
        raise HTTPException(status_code=404, detail=GENERIC_NOT_FOUND)
    return {"contract_id": contract_id, "binding": result}


__all__ = ["router"]
