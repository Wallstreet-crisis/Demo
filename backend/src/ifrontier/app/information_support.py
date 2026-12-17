"""Shared application-layer plumbing for the ``/information/*`` routes.

The routes in :mod:`ifrontier.app.information_api` are intentionally thin: the
domain services own all state, money and permission decisions.  This module
only carries the HTTP-boundary rules that must be identical for every
information route:

* the acting player is always derived from a verified room-bound session
  token (never from a body/query identity);
* write requests carry a stable ``request_key`` (body) or ``Idempotency-Key``
  header and are wrapped in the existing ``request_idempotency`` guard plus a
  real DB transaction, so a committed business effect and its replay record
  commit (or roll back) together;
* room-scoped service instances are taken from the RoomEngine when present
  (the same instances the production scheduler uses) and only fall back to
  read-only/zero-default construction when there is no engine;
* domain errors map to generic 4xx/5xx responses without leaking existence,
  private content, tracebacks or filesystem paths.
"""
from __future__ import annotations

import logging
import json
from typing import Any, Callable, Mapping

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from ifrontier.app.room_engine import room_manager
from ifrontier.infra.sqlite import contracts as contracts_db
from ifrontier.infra.sqlite import idempotency as idem
from ifrontier.infra.sqlite.db import room_id_var, transaction
from ifrontier.infra.sqlite.schema_guard import SchemaNotInitializedError
from ifrontier.services import attestation_world
from ifrontier.services import attestation_reference
from ifrontier.services.attestation_registry import (
    DEFAULT_SERVICE_ID,
    SERVICE_ACTIVE,
    SERVICE_KIND_DEFAULT_NPC,
    AttestationConflictError,
    AttestationError,
    AttestationNotFoundError,
    AttestationStateError,
    AttestationValidationError,
    BondCapacityError,
    ChallengeUnavailableError,
    PaymentError,
    ServiceUnavailableError,
)
from ifrontier.services.attestation_services import AttestationService
from ifrontier.services.auth import AuthError, same_actor, token_from_headers, verify_token
from ifrontier.services.credit_history_core import (
    CreditHistoryError,
    CreditHistoryNotFoundError,
    CreditHistoryValidationError,
)
from ifrontier.services.game_time import economic_now
from ifrontier.services.news_evidence import EvidenceError, NewsEvidenceService
from ifrontier.services.news_evidence_sources import (
    STATUS_CONFLICT,
    STATUS_CONTRACT_LOCKED,
    STATUS_INSUFFICIENT_EVIDENCE,
    STATUS_INVALID,
    STATUS_UNAUTHORIZED,
    STATUS_UNAVAILABLE,
    STATUS_VERSION_NOT_FOUND,
)

_log = logging.getLogger(__name__)

GENERIC_NOT_FOUND = "resource not found or not accessible"
AUTH_REQUIRED_DETAIL = "valid player token required"
ACTOR_MISMATCH_DETAIL = "request actor does not match authenticated player"
IDEMPOTENCY_REPLAYED_HEADER = "Idempotent-Replayed"
INTERNAL_ERROR_DETAIL = "internal error"
NOT_INITIALIZED_DETAIL = "information world is not initialized for this room"
TIME_OVERRIDE_DETAIL = "client-supplied time overrides are not accepted"

# Query parameters that would let a caller choose the observer's "now"/as-of
# cutoff on read endpoints.  Reads always use the room economic clock.
FORBIDDEN_TIME_QUERY_KEYS = frozenset(
    {"as_of", "now", "current_time", "current_time_utc", "economic_now", "tick_at"}
)

# Identity-bearing fields that must match the token owner when they appear at
# the top level of a body or in a query string.  ``authz.py`` already checks
# most actor field names globally; this superset closes the information-specific
# names (client_id / challenger_id / declared_by / operator_id / controller_id /
# observer_id) that are not in the global list.  ``subject_id`` and the
# ``request`` terms object are deliberately *not* checked: they name the
# subject of a certification or other parties, not the acting player.
IDENTITY_CLAIM_KEYS = frozenset(
    {
        "actor_id",
        "client_id",
        "challenger_id",
        "declared_by",
        "observer_id",
        "operator_id",
        "controller_id",
        "requester_id",
        "requester_user_id",
        "user_id",
        "player_id",
        "owner_id",
        "author_id",
        "editor_id",
        "signer",
        "joiner",
        "proposer",
        "approver",
        "from_actor_id",
        "from_user_id",
        "granter_id",
        "transferred_by",
        "buyer_user_id",
        "buyer_id",
        "account_id",
        "sender_id",
        "follower_id",
        "reviewer_id",
    }
)

# ---------------------------------------------------------------------------
# Small response helpers
# ---------------------------------------------------------------------------


def _safe_detail(value: object, default: str, *, max_length: int = 320) -> str:
    """Return a short, path-free message suitable for an HTTP error body."""
    text = " ".join(str(value or "").split())
    if not text:
        return default
    lowered = text.lower()
    if any(
        marker in lowered
        for marker in (
            "traceback",
            "sqlite",
            "select ",
            "insert ",
            "update ",
            "delete ",
            'file "',
            ".py",
            "\\",
        )
    ):
        return default
    if "/" in text and "http" not in lowered:
        # Paths or URL-like internals are never echoed back.
        return default
    return text[:max_length]


def _http(status_code: int, detail: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail=detail)


# ---------------------------------------------------------------------------
# Identity: token -> actor, never body/query
# ---------------------------------------------------------------------------


def require_actor(request: Request) -> str:
    """Return the verified player for this request or raise 401.

    The room comes from the request context installed by the room middleware;
    a token issued for another room therefore fails verification.
    """
    room = room_id_var.get()
    token = token_from_headers(dict(request.headers))
    actor = verify_token(token, room)
    if actor is None:
        raise _http(401, AUTH_REQUIRED_DETAIL)
    return actor


def enforce_identity_claims(
    *,
    actor: str,
    payload: Mapping[str, Any] | None = None,
    query: Any = None,
) -> None:
    """Reject any top-level identity that differs from the token owner (403)."""
    if payload is not None:
        for key in IDENTITY_CLAIM_KEYS:
            if key not in payload:
                continue
            value = payload.get(key)
            if value is None or value == "":
                continue
            values: Iterable[Any]
            if isinstance(value, (list, tuple, set)):
                values = value
            else:
                values = (value,)
            for item in values:
                if item is None or item == "":
                    continue
                if not same_actor(actor, item):
                    raise _http(403, ACTOR_MISMATCH_DETAIL)
    if query is not None:
        for key, value in query.multi_items() if hasattr(query, "multi_items") else query:
            if str(key) in IDENTITY_CLAIM_KEYS and value not in (None, ""):
                if not same_actor(actor, value):
                    raise _http(403, ACTOR_MISMATCH_DETAIL)


def reject_time_overrides(request: Request) -> None:
    """Refuse client-supplied read cutoffs (always use the room clock)."""
    for key in request.query_params.keys():
        if str(key).lower() in FORBIDDEN_TIME_QUERY_KEYS:
            raise _http(400, TIME_OVERRIDE_DETAIL)


# ---------------------------------------------------------------------------
# Room-scoped services
# ---------------------------------------------------------------------------


def room_services() -> tuple[AttestationService, NewsEvidenceService]:
    """Return the room's shared attestation/evidence services.

    Production rooms expose both on the RoomEngine created by
    ``start_schedulers``; using those instances keeps HTTP writes and the
    single scheduling tick on one service/adapter pair.  When no engine exists
    (pure read-only harnesses, unit tests) we construct services with
    ``ensure_defaults=False`` and link the evidence service to the same
    attestation instance, so a read can never seed the default agency or any
    other world state.
    """
    room = room_id_var.get()
    engine = room_manager.get_room_engine(room)
    attestation = getattr(engine, "attestation_service", None) if engine is not None else None
    if attestation is None:
        attestation = AttestationService(ensure_defaults=False)
    evidence = getattr(engine, "news_evidence_service", None) if engine is not None else None
    if evidence is None:
        evidence = NewsEvidenceService(attestation=attestation)
    return attestation, evidence


# ---------------------------------------------------------------------------
# Error mapping
# ---------------------------------------------------------------------------


def map_exception(exc: BaseException) -> HTTPException:
    """Map a domain/auth/db exception to a generic HTTP error."""
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, idem.IdempotencyError):
        return _http(int(exc.status_code), _safe_detail(exc.detail, "idempotency request rejected"))
    if isinstance(exc, AuthError):
        if int(exc.status_code) == 401:
            return _http(401, AUTH_REQUIRED_DETAIL)
        if int(exc.status_code) == 403:
            return _http(403, "request is not permitted")
        if int(exc.status_code) == 404:
            return _http(404, GENERIC_NOT_FOUND)
        return _http(int(exc.status_code), _safe_detail(str(exc), "authentication request rejected"))
    if isinstance(exc, AttestationNotFoundError):
        return _http(404, GENERIC_NOT_FOUND)
    if isinstance(exc, AttestationValidationError):
        return _http(400, _safe_detail(exc, "invalid attestation request"))
    if isinstance(exc, AttestationConflictError):
        return _http(409, _safe_detail(exc, "attestation request conflicts with an existing record"))
    if isinstance(exc, ServiceUnavailableError):
        return _http(503, _safe_detail(exc, "attestation service is not available"))
    if isinstance(exc, BondCapacityError):
        return _http(409, _safe_detail(exc, "guarantee capacity is insufficient"))
    if isinstance(exc, PaymentError):
        return _http(409, _safe_detail(exc, "required payment could not be applied"))
    if isinstance(exc, ChallengeUnavailableError):
        return _http(409, _safe_detail(exc, "challenge is not available"))
    if isinstance(exc, AttestationStateError):
        return _http(409, _safe_detail(exc, "operation is not valid in the current state"))
    if isinstance(exc, AttestationError):
        return _http(400, _safe_detail(exc, "invalid attestation request"))
    if isinstance(exc, CreditHistoryNotFoundError):
        return _http(404, GENERIC_NOT_FOUND)
    if isinstance(exc, CreditHistoryValidationError):
        return _http(400, _safe_detail(exc, "invalid credit history query"))
    if isinstance(exc, CreditHistoryError):
        return _http(400, _safe_detail(exc, "invalid credit history query"))
    if isinstance(exc, EvidenceError):
        status = str(exc.status or "").upper()
        if status in {STATUS_UNAUTHORIZED, STATUS_VERSION_NOT_FOUND, STATUS_UNAVAILABLE}:
            return _http(404, GENERIC_NOT_FOUND)
        if status in {STATUS_CONFLICT, STATUS_CONTRACT_LOCKED}:
            return _http(409, _safe_detail(exc.reason, "evidence request conflicts with an existing record"))
        if status in {STATUS_INSUFFICIENT_EVIDENCE, STATUS_INVALID}:
            return _http(400, _safe_detail(exc.reason, "invalid evidence request"))
        return _http(400, "invalid evidence request")
    if isinstance(exc, SchemaNotInitializedError):
        return _http(503, NOT_INITIALIZED_DETAIL)
    if isinstance(exc, ValueError):
        return _http(400, _safe_detail(exc, "invalid request"))
    return _http(500, INTERNAL_ERROR_DETAIL)


def raise_for_evidence_result(
    result: Mapping[str, Any] | None, *, readonly: bool = False
) -> None:
    """Raise the mapped HTTP error for a failed evidence-service result.

    Evidence service methods return ``{"ok": False, "status": ...}`` instead of
    raising; a success returns silently.  For writes this is called inside the
    business transaction so a failed operation rolls back all prior steps
    (including materials already submitted by a combined challenge call).
    """
    if not isinstance(result, Mapping) or result.get("ok") is True:
        return
    status = str(result.get("status") or "").upper()
    initialization = result.get("initialization")
    not_initialized = (
        isinstance(initialization, Mapping)
        and str(initialization.get("status") or "") == "not_initialized"
    )
    if status == STATUS_UNAVAILABLE:
        if readonly:
            # On a read, an unavailable source is indistinguishable from a
            # missing/unauthorised target (no existence or schema oracle).
            if not_initialized:
                return
            raise _http(404, GENERIC_NOT_FOUND)
        if not_initialized:
            raise _http(503, NOT_INITIALIZED_DETAIL)
        raise _http(503, "evidence source is not available")
    if status in {STATUS_UNAUTHORIZED, STATUS_VERSION_NOT_FOUND}:
        raise _http(404, GENERIC_NOT_FOUND)
    if status in {STATUS_CONFLICT, STATUS_CONTRACT_LOCKED}:
        raise _http(409, _safe_detail(result.get("reason"), "evidence request conflicts with an existing record"))
    if status in {STATUS_INSUFFICIENT_EVIDENCE, STATUS_INVALID}:
        raise _http(400, _safe_detail(result.get("reason"), "invalid evidence request"))
    raise _http(400, _safe_detail(result.get("reason"), "evidence request rejected"))


def is_not_initialized_result(result: Mapping[str, Any] | None) -> bool:
    """True when an evidence read result reports a missing (unmigrated) schema."""
    if not isinstance(result, Mapping) or result.get("ok") is True:
        return False
    initialization = result.get("initialization")
    return (
        isinstance(initialization, Mapping)
        and str(initialization.get("status") or "") == "not_initialized"
    )


# ---------------------------------------------------------------------------
# Read wrapper
# ---------------------------------------------------------------------------


def call_read(fn: Callable[[], Any], *, allow_not_initialized: bool = False) -> Any:
    """Run a read-only service call, mapping errors without writing anything."""
    try:
        return fn()
    except SchemaNotInitializedError as exc:
        if allow_not_initialized:
            return None
        raise _http(404, GENERIC_NOT_FOUND) from exc
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - mapped to a generic HTTP error
        mapped = map_exception(exc)
        if mapped.status_code >= 500 and not isinstance(exc, HTTPException):
            _log.exception("information read failed")
        raise mapped from exc


# ---------------------------------------------------------------------------
# Write idempotency + transaction wrapper
# ---------------------------------------------------------------------------


def _normalize_key(value: object) -> str | None:
    try:
        return idem.normalize_request_key(value)
    except idem.IdempotencyError as exc:
        raise _http(int(exc.status_code), _safe_detail(exc.detail, "invalid request key")) from exc


def resolve_write_key(request: Request, payload: Mapping[str, Any]) -> str:
    """Resolve ``Idempotency-Key`` header / ``request_key`` body (required)."""
    header_key = _normalize_key(request.headers.get("idempotency-key"))
    body_key = _normalize_key(payload.get("request_key"))
    if header_key is not None and body_key is not None and header_key != body_key:
        raise _http(
            400,
            "IDEMPOTENCY_KEY_CONFLICT: Idempotency-Key header and request_key body field disagree",
        )
    key = header_key or body_key
    if key is None:
        raise _http(400, "request_key or Idempotency-Key is required for write operations")
    return key


def ensure_schema_ready(required: Iterable[str]) -> None:
    """Refuse a write in an unmigrated room before any claim/side effect."""
    needed = tuple(required)
    if not needed:
        return
    checks = {
        "attestation": attestation_world.attestation_schema_status,
        "news_evidence": attestation_world.news_evidence_schema_status,
    }
    for name in needed:
        check = checks.get(name)
        if check is None:
            continue
        if not check().get("schema_ready"):
            raise _http(503, NOT_INITIALIZED_DETAIL)


def run_write(
    *,
    request: Request,
    actor: str,
    endpoint: str,
    payload: Mapping[str, Any],
    required_schema: Iterable[str],
    fn: Callable[[Any, str], dict[str, Any]],
) -> dict[str, Any] | JSONResponse:
    """Execute one keyed write atomically with replay/conflict semantics.

    * The key is required (header or body).  The first successful response is
      stored together with the business effects in the same transaction.
    * Identical retries replay the stored response (``Idempotent-Replayed:
      true``) without touching the services; a different payload under the same
      key is rejected with 409 before any side effect.
    * A failure rolls the transaction back, releases the key (so it may be
      retried) and maps to a generic HTTP error.
    * ``fn(now, request_key)`` runs inside the transaction and must return a
      JSON-serialisable dict; service-level idempotency keys receive the same
      resolved key.
    """
    key = resolve_write_key(request, payload)
    ensure_schema_ready(required_schema)
    fingerprint = {str(k): v for k, v in payload.items() if str(k) != "request_key"}
    try:
        guard = idem.start(endpoint=endpoint, actor=actor, request_key=key, payload=fingerprint)
    except idem.IdempotencyError as exc:
        raise map_exception(exc) from exc

    try:
        if guard.replay is not None:
            return JSONResponse(
                status_code=int(guard.replay.status_code),
                content=guard.replay.body,
                headers={IDEMPOTENCY_REPLAYED_HEADER: "true"},
            )
        try:
            with transaction():
                now = economic_now()
                result = fn(now, key)
                if not isinstance(result, Mapping):
                    raise TypeError("write handler must return a mapping")
                body = dict(result)
                guard.finalize(body)
            guard.mark_committed()
            return body
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - mapped below, never leaks internals
            mapped = map_exception(exc)
            if mapped.status_code >= 500 and not isinstance(exc, (SchemaNotInitializedError,)):
                _log.exception("information write failed: %s", endpoint)
            raise mapped from exc
    finally:
        guard.close()


# ---------------------------------------------------------------------------
# Write-field guards and read/write request preparation
# ---------------------------------------------------------------------------

# Extra fields that are never part of a write contract: trusted time, a
# pre-cooked ruling/conclusion, or a self-assigned service identity.
_FORBIDDEN_WRITE_KEYS = frozenset(
    {"ruling", "conclusion", "adjudication", "verdict", "review_result", "tick", "tick_at"}
)
_SERVICE_FORBIDDEN_KEYS = frozenset({"bond_account", "operating_account", "adapter_id"})
_CHALLENGE_FORBIDDEN_KEYS = frozenset(
    {"decision", "material_ids", "item_ids", "reviewer_id"}
)


def parse_model(model: type[BaseModel], raw: dict[str, Any]) -> Any:
    """Validate a request model, mapping field errors to a 400 without values."""
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        fields: list[str] = []
        for error in exc.errors():
            loc = error.get("loc") or ()
            if loc:
                fields.append(str(loc[0]))
        suffix = (": " + ", ".join(sorted(set(fields)))) if fields else ""
        raise _http(400, "invalid request body" + suffix) from exc


def reject_override_fields(
    raw: Mapping[str, Any], *, extra: frozenset[str] = frozenset()
) -> None:
    """Refuse trusted-time/adjudication/unsupported fields in a write body."""
    for key in raw:
        lowered = str(key).lower()
        if lowered in FORBIDDEN_TIME_QUERY_KEYS:
            raise _http(400, TIME_OVERRIDE_DETAIL)
        if lowered in _FORBIDDEN_WRITE_KEYS:
            raise _http(400, "trusted time or adjudication cannot be supplied by a client")
        if lowered in extra:
            raise _http(400, f"field is not accepted: {key}")


def prepare_write(
    request: Request,
    raw: Mapping[str, Any],
    *,
    extra_forbidden: frozenset[str] = frozenset(),
) -> str:
    """Verify token actor, reject foreign identities and trusted-field overrides."""
    actor = require_actor(request)
    enforce_identity_claims(actor=actor, payload=raw, query=request.query_params)
    reject_time_overrides(request)
    reject_override_fields(raw, extra=extra_forbidden)
    return actor


def prepare_read(request: Request) -> str:
    """Verify token actor, reject foreign identities and time overrides."""
    actor = require_actor(request)
    enforce_identity_claims(actor=actor, query=request.query_params)
    reject_time_overrides(request)
    return actor


async def raw_json_body(request: Request) -> dict[str, Any]:
    """Read the raw JSON object (used for body validation and fingerprints)."""
    try:
        raw = await request.json()
    except Exception as exc:  # noqa: BLE001 - malformed client input
        raise _http(400, "invalid JSON body") from exc
    if not isinstance(raw, dict):
        raise _http(400, "request body must be a JSON object")
    return raw


def contract_bindings(contract_id: str) -> list[dict[str, Any]]:
    """Normalised attestation bindings declared by a contract's stored terms."""
    record = contracts_db.get_contract_as_dict(contract_id)
    if not record:
        return []
    try:
        terms = json.loads(record.get("terms_json") or "{}")
    except (TypeError, ValueError):
        return []
    return attestation_reference.extract_contract_bindings(terms)


def is_default_npc_service(service: Any) -> bool:
    """Deterministic auto-accept policy: only the registered default issuer.

    A player agency (including one whose token claims a similar name) can never
    satisfy this check, because only the reserved ``registry:default`` service
    row with kind ``DEFAULT_NPC`` and status ``ACTIVE`` qualifies, and the
    default identity cannot be claimed by a player session.
    """
    if not isinstance(service, dict):
        return False
    return (
        str(service.get("service_id") or "") == DEFAULT_SERVICE_ID
        and str(service.get("kind") or "") == SERVICE_KIND_DEFAULT_NPC
        and str(service.get("status") or "") == SERVICE_ACTIVE
    )


def attestation_ready() -> bool:
    return bool(attestation_world.attestation_schema_status().get("schema_ready"))


def news_evidence_ready() -> bool:
    return bool(attestation_world.news_evidence_schema_status().get("schema_ready"))


def not_initialized_payload(module: str) -> dict[str, Any]:
    """Structured read-only refusal for an old/unmigrated room (no DDL)."""
    if module == "attestation":
        status = attestation_world.attestation_schema_status()
        reason = "attestation_schema_not_initialized"
    else:
        status = attestation_world.news_evidence_schema_status()
        reason = "news_evidence_schema_not_initialized"
    return {
        "ok": False,
        "status": "UNAVAILABLE",
        "reason": reason,
        "initialization": {
            "status": "not_initialized",
            "missing_tables": list(status.get("missing_tables") or []),
        },
    }


# ---------------------------------------------------------------------------
# Request models shared by the route handlers
# ---------------------------------------------------------------------------


class ServiceRegisterRequest(BaseModel):
    service_id: str | None = None
    display_name: str | None = None
    pricing: dict[str, Any] | None = None
    capabilities: list[str] | None = None
    domains: list[str] | None = None
    liability_limit: float | None = None
    reviewer_service_id: str | None = None
    terms: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None
    request_key: str | None = None


class ServiceExitRequest(BaseModel):
    note: str = ""
    request_key: str | None = None


class AttestationRequestCreate(BaseModel):
    service_id: str
    request: dict[str, Any]
    request_key: str | None = None


class AttestationRespondRequest(BaseModel):
    decision: str
    note: str = ""
    counter_terms: dict[str, Any] | None = None
    request_key: str | None = None


class AttestationAcceptRequest(BaseModel):
    request_key: str | None = None


class ChallengeCreateRequest(BaseModel):
    grounds: str
    claim_id: str | None = None
    pack_id: str | None = None
    materials: list[dict[str, Any]] | None = None
    adapter_signals: dict[str, list[str]] | None = None
    appeal_of: str | None = None
    request_key: str | None = None


class EvidenceReferenceRequest(BaseModel):
    kind: str
    variant_id: str | None = None
    card_id: str | None = None
    delivery_id: str | None = None
    event_id: str | None = None
    right_event_id: str | None = None
    claim_id: str | None = None
    message_id: str | None = None
    declaration_id: str | None = None
    source_group: str | None = None
    request_key: str | None = None


class EvidencePackCreateRequest(BaseModel):
    items: list[dict[str, Any]]
    purpose: str = "DISPUTE"
    case_id: str | None = None
    contract_id: str | None = None
    dispute_ref: str | None = None
    title: str = ""
    summary: str = ""
    metadata: dict[str, Any] | None = None
    request_key: str | None = None


class EvidencePackSubmitRequest(BaseModel):
    case_id: str
    item_ids: list[str] | None = None
    adapter_signals: dict[str, list[str]] | None = None
    request_key: str | None = None


class EvidenceDiscloseRequest(BaseModel):
    scope_type: str = "PUBLIC"
    scope_ref: str | None = None
    item_ids: list[str] | None = None
    reader_ids: list[str] | None = None
    request_key: str | None = None


class EvidenceDeclarationRequest(BaseModel):
    text: str
    declared_at: str | None = None
    subject_ref: str | None = None
    source_ref: str | None = None
    request_key: str | None = None


class MaterialSubmitRequest(BaseModel):
    title: str
    text: str = ""
    content: dict[str, Any] | None = None
    visibility: str | None = None
    authorized_readers: list[str] | None = None
    replaces_material_id: str | None = None
    request_key: str | None = None


__all__ = [
    "GENERIC_NOT_FOUND",
    "AUTH_REQUIRED_DETAIL",
    "ACTOR_MISMATCH_DETAIL",
    "IDEMPOTENCY_REPLAYED_HEADER",
    "TIME_OVERRIDE_DETAIL",
    "require_actor",
    "enforce_identity_claims",
    "reject_time_overrides",
    "room_services",
    "map_exception",
    "raise_for_evidence_result",
    "is_not_initialized_result",
    "call_read",
    "resolve_write_key",
    "ensure_schema_ready",
    "run_write",
    "parse_model",
    "reject_override_fields",
    "prepare_write",
    "prepare_read",
    "raw_json_body",
    "contract_bindings",
    "is_default_npc_service",
    "attestation_ready",
    "news_evidence_ready",
    "not_initialized_payload",
    "_FORBIDDEN_WRITE_KEYS",
    "_SERVICE_FORBIDDEN_KEYS",
    "_CHALLENGE_FORBIDDEN_KEYS",
    "ServiceRegisterRequest",
    "ServiceExitRequest",
    "AttestationRequestCreate",
    "AttestationRespondRequest",
    "AttestationAcceptRequest",
    "ChallengeCreateRequest",
    "EvidenceReferenceRequest",
    "EvidencePackCreateRequest",
    "EvidencePackSubmitRequest",
    "EvidenceDiscloseRequest",
    "EvidenceDeclarationRequest",
    "MaterialSubmitRequest",
]
