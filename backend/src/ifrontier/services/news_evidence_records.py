"""Receipt, attestation-claim, chat-history and declaration resolution.

Receipts reuse contract/ledger/right events and the existing minimal-disclosure
redaction policy.  Claims are read through the public ``AttestationService``
interface.  Chat messages and recorded declarations are assertions only.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services.account_authority import account_readable_by
from ifrontier.services.explanations.access import (
    EvidenceAccess,
    contract_readable_by,
    redact_condition_evidence,
    redact_rule_executed_payload,
    redact_transfer_evidence,
)
from ifrontier.services.game_time import economic_now, parse_time_utc

from ifrontier.services.news_evidence_primitives import *  # noqa: F401,F403
from ifrontier.services.attestation_world import (
    attestation_schema_status,
    is_schema_not_initialized_error,
    news_evidence_schema_status,
)

__all__ = [
    "_redact_event_payload",
    "_receipt_event_ref",
    "_event_contract_id",
    "_receipt_digest",
    "_ledger_entries_for_events",
    "_right_event_access",
    "resolve_receipt",
    "_attestation_service",
    "_claim_public_view",
    "resolve_claim",
    "_chat_message_row",
    "_chat_time",
    "_chat_access",
    "resolve_chat_message",
    "declaration_digest",
    "declaration_item",
    "resolve_declaration_ref",
]


def _redact_event_payload(
    event_type: str, payload: Mapping[str, Any], actor: object, *, contract_id: str | None
) -> tuple[dict[str, Any], bool]:
    """Apply the existing minimal-disclosure policy to a contract receipt."""
    logical = str(event_type or "").lower()
    if logical.startswith("eventtype."):
        logical = logical[len("eventtype.") :].replace("_", ".")
    out = dict(payload)
    redacted = False
    if logical == "contract.rule_executed":
        redacted_view = redact_rule_executed_payload(out, actor, contract_id=contract_id)
        return dict(redacted_view or {}), bool((redacted_view or {}).get("redacted"))
    access = EvidenceAccess(actor, contract_id=contract_id)
    if isinstance(out.get("transfer_evidence"), dict):
        out["transfer_evidence"] = redact_transfer_evidence(out["transfer_evidence"], access)
        redacted = redacted or bool((out.get("transfer_evidence") or {}).get("redacted"))
    if isinstance(out.get("condition_evidence"), dict):
        out["condition_evidence"] = redact_condition_evidence(out["condition_evidence"], access)
        redacted = redacted or bool((out.get("condition_evidence") or {}).get("redacted"))
    if isinstance(out.get("shortfall_by_from"), dict):
        new_short: dict[str, Any] = {}
        statuses: dict[str, str] = {}
        for key, value in out["shortfall_by_from"].items():
            if access.account_authorized(key):
                new_short[key] = value
            else:
                new_short[key] = None
                statuses[key] = "insufficient_permission"
                redacted = True
        out["shortfall_by_from"] = new_short
        if statuses:
            out["shortfall_by_from_status"] = statuses
    if redacted:
        out["redacted"] = True
        out["permission"] = "insufficient_permission"
    return out, redacted


def _receipt_event_ref(event_id: str) -> tuple[dict[str, Any] | None, str | None]:
    """Find one event row; prefer the general event log, then right_events."""
    try:
        row = _fetchone(
            "SELECT event_id, event_type, occurred_at, correlation_id, causation_id, "
            "actor_json, payload_json, contract_id FROM events WHERE event_id = ? LIMIT 1",
            (event_id,),
        )
    except EvidenceError:
        row = None
    if row is not None:
        return row, "events"
    try:
        right = _fetchone("SELECT * FROM right_events WHERE event_id = ? LIMIT 1", (event_id,))
    except EvidenceError:
        right = None
    if right is not None:
        return right, "right_events"
    return None, None


def _event_contract_id(event_row: Mapping[str, Any]) -> str | None:
    cid = event_row.get("contract_id")
    if cid:
        return str(cid)
    payload = _json_obj(event_row.get("payload_json"))
    return str(payload.get("contract_id") or "") or None


def _receipt_digest(
    *,
    ref_table: str,
    event_row: Mapping[str, Any],
    ledger_entries: Sequence[Mapping[str, Any]],
) -> str:
    payload = _json_obj(event_row.get("payload_json")) if ref_table == "events" else {}
    core: dict[str, Any] = {
        "kind": "receipt",
        "ref_table": ref_table,
        "event_id": str(event_row.get("event_id") or ""),
        "event_type": str(event_row.get("event_type") or ""),
        "occurred_at": iso(event_row.get("occurred_at")),
        "actor": _json_obj(event_row.get("actor_json")) if ref_table == "events" else None,
        "payload": payload,
        "ledger": [
            {
                "entry_id": str(e.get("entry_id") or ""),
                "account_id": normalize_identity(e.get("account_id")),
                "asset_type": str(e.get("asset_type") or ""),
                "symbol": str(e.get("symbol") or ""),
                "delta": float(e.get("delta") or 0.0),
            }
            for e in ledger_entries
        ],
    }
    if ref_table == "right_events":
        core.update(
            {
                "credential_id": str(event_row.get("credential_id") or ""),
                "event_type": str(event_row.get("event_type") or ""),
                "from_holder": normalize_identity(event_row.get("from_holder")),
                "to_holder": normalize_identity(event_row.get("to_holder")),
                "holder_id": normalize_identity(event_row.get("holder_id")),
                "version": int(event_row.get("version") or 0),
                "actor_id": normalize_identity(event_row.get("actor_id")),
            }
        )
    return digest(core)


def _ledger_entries_for_events(event_ids: Sequence[str]) -> list[dict[str, Any]]:
    """Ledger legs for an event; contract settlements are keyed by ``settlement_event_id``."""
    ids = [str(i) for i in event_ids if str(i or "").strip()]
    if not ids:
        return []
    unique = list(dict.fromkeys(ids))
    marks = ",".join("?" for _ in unique)
    try:
        rows = _fetchall(
            f"SELECT entry_id, account_id, asset_type, symbol, delta, event_id, created_at "
            f"FROM ledger_entries WHERE event_id IN ({marks}) ORDER BY event_id ASC, entry_id ASC",
            tuple(unique),
        )
    except EvidenceError:
        rows = []
    return rows


def _right_event_access(actor: object, row: Mapping[str, Any]) -> list[str]:
    bases: list[str] = []
    holders = [
        row.get("from_holder"),
        row.get("to_holder"),
        row.get("holder_id"),
        row.get("actor_id"),
    ]
    if _any_identity(actor, holders):
        bases.append("RIGHT_HOLDER")
    for holder in holders:
        if holder and account_readable_by(actor, holder):
            if "ACCOUNT_CONTROLLER" not in bases:
                bases.append("ACCOUNT_CONTROLLER")
    return bases


def resolve_receipt(
    actor: object,
    *,
    event_id: str | None = None,
    right_event_id: str | None = None,
    now: object | None = None,
) -> dict[str, Any]:
    """Resolve a transaction receipt (contract event, ledger event or right event)."""
    eid = str(event_id or "").strip() or None
    rid = str(right_event_id or "").strip() or None
    if rid and not eid:
        eid = rid
    if not eid:
        raise EvidenceError(STATUS_INVALID, "event_id is required")
    if is_public_observer(actor):
        raise EvidenceError(STATUS_UNAUTHORIZED, "receipt not accessible")

    row, ref_table = _receipt_event_ref(eid)
    if row is None:
        raise EvidenceError(STATUS_UNAUTHORIZED, "receipt not accessible")
    if ref_table == "right_events" and right_event_id is None and event_id is not None:
        # An explicit event_id may legitimately denote a right event.
        pass

    bases: list[str] = []
    contract_id: str | None = None
    contract_title: str | None = None
    contract_terms_digest: str | None = None
    ledger: list[dict[str, Any]] = []
    if ref_table == "events":
        contract_id = _event_contract_id(row)
        payload_full = _json_obj(row.get("payload_json"))
        ledger_event_ids = [eid]
        settlement_event_id = str(payload_full.get("settlement_event_id") or "").strip()
        if settlement_event_id and settlement_event_id != eid:
            ledger_event_ids.append(settlement_event_id)
        ledger = _ledger_entries_for_events(ledger_event_ids)
        if contract_id and contract_readable_by(actor, contract_id):
            bases.append("CONTRACT_PARTY")
        if any(account_readable_by(actor, entry.get("account_id")) for entry in ledger):
            bases.append("ACCOUNT_CONTROLLER")
        actor_json = _json_obj(row.get("actor_json"))
        if identities_match(actor, actor_json.get("user_id")) or identities_match(actor, actor_json.get("agent_id")):
            bases.append("EVENT_ACTOR")
        if not bases:
            raise EvidenceError(STATUS_UNAUTHORIZED, "receipt not accessible")
        payload, redacted = _redact_event_payload(
            str(row.get("event_type") or ""), payload_full, actor, contract_id=contract_id
        )
        if contract_id:
            contract = get_contract_record(contract_id)
            if contract is not None:
                contract_title = str(contract.title or "")
                terms = _json_obj(contract.terms_json)
                contract_terms_digest = digest(terms) if terms else None
        right_snapshot = None
        source_group = f"contract:{contract_id}" if contract_id else f"event:{eid}"
        ledger_entries = ledger
        ledger_ids_snapshot = ledger_event_ids
        obtained_at = iso(row.get("occurred_at"))
        actor_snapshot = actor_json
    else:
        right_payload = _json_obj(row.get("payload_json"))
        bases = _right_event_access(actor, row)
        if not bases:
            raise EvidenceError(STATUS_UNAUTHORIZED, "receipt not accessible")
        contract_id = str(right_payload.get("contract_id") or "") or None
        right_snapshot = {
            "credential_id": str(row.get("credential_id") or ""),
            "event_type": str(row.get("event_type") or ""),
            "from_holder": normalize_identity(row.get("from_holder")),
            "to_holder": normalize_identity(row.get("to_holder")),
            "holder_id": normalize_identity(row.get("holder_id")),
            "version": int(row.get("version") or 0),
            "occurred_at": iso(row.get("occurred_at")),
            "actor_id": normalize_identity(row.get("actor_id")),
            "payload": right_payload,
        }
        source_group = f"rights:{row.get('credential_id') or eid}"
        payload = right_payload
        redacted = False
        ledger_entries = []
        ledger_ids_snapshot = []
        obtained_at = iso(row.get("occurred_at"))
        actor_snapshot = {"user_id": normalize_identity(row.get("actor_id"))}

    content_digest = _receipt_digest(ref_table=ref_table, event_row=row, ledger_entries=ledger_entries)
    logical_type = str(row.get("event_type") or "")
    snapshot = {
        "schema": "news_evidence.receipt.v1",
        "kind": "receipt",
        "ref_table": ref_table,
        "event_id": eid,
        "event_type": logical_type,
        "occurred_at": iso(row.get("occurred_at")),
        "actor": actor_snapshot,
        "contract_id": contract_id,
        "contract_title": contract_title,
        "contract_terms_digest": contract_terms_digest,
        "payload": payload,
        "payload_redacted": bool(redacted),
        "ledger_event_ids": ledger_ids_snapshot,
        "ledger_entries": [
            {
                "entry_id": str(e.get("entry_id") or ""),
                "account_id": normalize_identity(e.get("account_id")),
                "asset_type": str(e.get("asset_type") or ""),
                "symbol": str(e.get("symbol") or ""),
                "delta": float(e.get("delta") or 0.0),
                "created_at": iso(e.get("created_at")),
            }
            for e in ledger_entries
        ],
        "right_event": right_snapshot,
        "source_group": source_group,
    }
    return {
        "kind": "receipt",
        "evidence_key": f"receipt:{ref_table}:{eid}",
        "version_id": eid,
        "content_digest": content_digest,
        "text_digest": None,
        "source_group": source_group,
        "source_group_source": "derived",
        "visibility_class": "PRIVATE",
        "assertion_only": False,
        "permissions": permission_map(read=True, hold=True, public_disclosure=True, resale=False),
        "permission_basis": bases,
        "obtained_at": obtained_at,
        "delivered_at": None,
        "disclosed_at": None,
        "recorded_at": obtained_at,
        "snapshot": snapshot,
        "origin": {
            "kind": "receipt",
            "ref_table": ref_table,
            "event_id": eid,
            "contract_id": contract_id,
            "credential_id": str(row.get("credential_id") or "") or None,
        },
    }


# ---------------------------------------------------------------------------
# Attestation claim resolution (public interface only)
# ---------------------------------------------------------------------------


def _attestation_service(attestation: Any | None = None) -> Any:
    if attestation is not None:
        return attestation
    from ifrontier.services.attestation_services import AttestationService

    # Read-only default: resolving a statement must not register the default
    # agencies or create schema as a side effect.
    return AttestationService(ensure_defaults=False)


def _claim_public_view(svc: Any, claim_id: str) -> dict[str, Any] | None:
    try:
        return svc.get_claim("public", claim_id)
    except Exception:
        return None


def resolve_claim(
    actor: object,
    *,
    claim_id: str | None = None,
    now: object | None = None,
    attestation: Any | None = None,
) -> dict[str, Any]:
    """Resolve an issued attestation statement through its public read API."""
    cid = str(claim_id or "").strip()
    if not cid:
        raise EvidenceError(STATUS_INVALID, "claim_id is required")
    schema = attestation_schema_status()
    if not schema["schema_ready"]:
        raise EvidenceError(STATUS_UNAVAILABLE, "attestation_schema_not_initialized")
    svc = _attestation_service(attestation)
    observer = "public" if is_public_observer(actor) else actor
    try:
        view = svc.get_claim(observer, cid)
    except Exception as exc:
        if is_schema_not_initialized_error(exc):
            raise EvidenceError(STATUS_UNAVAILABLE, "attestation_schema_not_initialized") from exc
        raise EvidenceError(STATUS_UNAUTHORIZED, "attestation statement not accessible") from exc
    if not isinstance(view, Mapping):
        raise EvidenceError(STATUS_UNAUTHORIZED, "attestation statement not accessible")
    view = dict(view)
    public_view = _claim_public_view(svc, cid)
    is_public = public_view is not None and (public_view.get("disclosed_at") or is_public_observer(actor))
    is_case_reader = "evidence_refs" in view
    issuer = normalize_identity(view.get("issuer_id") or view.get("signer_id"))
    signer = normalize_identity(view.get("signer_id"))
    bases: list[str] = []
    if is_public:
        bases.append("PUBLIC_DISCLOSURE")
    if is_case_reader:
        bases.append("CASE_READER")
    if identities_match(actor, issuer) or identities_match(actor, signer):
        bases.append("ISSUER")
    if not bases:
        bases.append("PUBLIC_DISCLOSURE" if is_public else "CASE_READER")
    selected = {
        key: view.get(key)
        for key in (
            "claim_id",
            "case_id",
            "root_claim_id",
            "issuer_id",
            "signer_id",
            "statement_kind",
            "conclusion",
            "version",
            "supersedes_claim_id",
            "corrects_claim_id",
            "period_index",
            "observation_start",
            "observation_end",
            "proposition_id",
            "proposition_text",
            "protocol_version",
            "issued_at",
            "effective_from",
            "disclosed_at",
            "valid_until",
            "validity_status",
            "superseded_at",
            "superseded_by_claim_id",
            "withdrawn_at",
            "investigated",
            "challengeable_until",
            "public_summary",
            "basis",
        )
    }
    core = {
        "kind": "attestation_claim",
        "claim_id": cid,
        "case_id": str(selected.get("case_id") or ""),
        "root_claim_id": str(selected.get("root_claim_id") or ""),
        "version": int(selected.get("version") or 1),
        "conclusion": str(selected.get("conclusion") or ""),
        "statement_kind": str(selected.get("statement_kind") or ""),
        "proposition_id": str(selected.get("proposition_id") or ""),
        "proposition_text": str(selected.get("proposition_text") or ""),
        "observation_start": iso(selected.get("observation_start")),
        "observation_end": iso(selected.get("observation_end")),
        "period_index": selected.get("period_index"),
        "protocol_version": str(selected.get("protocol_version") or ""),
        "issued_at": iso(selected.get("issued_at")),
        "issuer_id": issuer,
        "signer_id": signer,
        "public_summary": str(selected.get("public_summary") or ""),
    }
    content_digest = digest(core)
    issued_at = iso(selected.get("issued_at"))
    disclosed_at = iso(selected.get("disclosed_at"))
    obtained_at = issued_at if (is_case_reader or "ISSUER" in bases) else disclosed_at
    holds = bool(is_case_reader or "ISSUER" in bases)
    source_group = f"attestation:{issuer or 'unknown'}"
    snapshot = {
        "schema": "news_evidence.attestation_claim.v1",
        "kind": "attestation_claim",
        **selected,
        "issued_at": issued_at,
        "disclosed_at": disclosed_at,
        "observation_start": iso(selected.get("observation_start")),
        "observation_end": iso(selected.get("observation_end")),
        "public": bool(is_public),
        "case_reader": bool(is_case_reader),
        "assertion_only": True,
        "not_a_fact": True,
        "source_group": source_group,
    }
    return {
        "kind": "attestation_claim",
        "evidence_key": f"claim:{cid}",
        "version_id": cid,
        "content_digest": content_digest,
        "text_digest": None,
        "source_group": source_group,
        "source_group_source": "derived",
        "visibility_class": "PUBLIC" if is_public else "PRIVATE",
        "assertion_only": True,
        "permissions": permission_map(
            read=True,
            hold=holds,
            # Non-public attestation statements may only be disclosed through
            # the attestation service's own disclose_statement authority.
            public_disclosure=bool(is_public),
            resale=False,
        ),
        "permission_basis": bases,
        "obtained_at": obtained_at,
        "delivered_at": None,
        "disclosed_at": disclosed_at,
        "recorded_at": issued_at,
        "snapshot": snapshot,
        "origin": {
            "kind": "attestation_claim",
            "claim_id": cid,
            "root_claim_id": str(selected.get("root_claim_id") or cid),
            "case_id": str(selected.get("case_id") or ""),
            "issuer_id": issuer,
        },
    }


# ---------------------------------------------------------------------------
# Chat message resolution (history as evidence)
# ---------------------------------------------------------------------------


def _chat_message_row(message_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    message = _fetchone("SELECT * FROM chat_messages WHERE message_id = ? LIMIT 1", (message_id,))
    if message is None:
        return None, None
    thread = _fetchone("SELECT * FROM chat_threads WHERE thread_id = ? LIMIT 1", (message.get("thread_id"),))
    return message, thread


def _chat_time(message_id: str, message: Mapping[str, Any]) -> str | None:
    aliases = _event_aliases("chat.message.sent")
    row = _fetchone(
        f"SELECT occurred_at FROM events WHERE event_type IN ({','.join('?' for _ in aliases)}) "
        f"AND json_extract(payload_json, '$.message_id') = ? ORDER BY occurred_at ASC LIMIT 1",
        (*aliases, message_id),
    )
    return iso((row or {}).get("occurred_at")) or iso(message.get("created_at"))


def _chat_access(actor: object, message: Mapping[str, Any], thread: Mapping[str, Any]) -> list[str]:
    kind = str(thread.get("kind") or "").upper()
    if kind == "PUBLIC":
        return ["PUBLIC_CHAT"]
    if is_public_observer(actor):
        return []
    participants = [thread.get("participant_a"), thread.get("participant_b")]
    if _any_identity(actor, participants):
        bases = ["PM_PARTICIPANT"]
        if identities_match(actor, message.get("sender_id")):
            bases.append("PM_SENDER")
        return bases
    return []


def resolve_chat_message(
    actor: object,
    *,
    message_id: str | None = None,
    now: object | None = None,
) -> dict[str, Any]:
    """Resolve one persisted chat message the actor participated in / can read."""
    mid = str(message_id or "").strip()
    if not mid:
        raise EvidenceError(STATUS_INVALID, "message_id is required")
    message, thread = _chat_message_row(mid)
    if message is None or thread is None:
        raise EvidenceError(STATUS_UNAUTHORIZED, "chat message not accessible")
    bases = _chat_access(actor, message, thread)
    if not bases:
        raise EvidenceError(STATUS_UNAUTHORIZED, "chat message not accessible")
    payload = _json_obj(message.get("payload_json"))
    anonymous = bool(payload.get("anonymous"))
    thread_kind = str(thread.get("kind") or "").upper()
    sender = normalize_identity(message.get("sender_id"))
    sender_visible = None if anonymous else sender
    display = str(payload.get("sender_display") or sender or "")
    issued_at = _chat_time(mid, message)
    text = str(message.get("content") or "")
    core = {
        "kind": "chat_message",
        "message_id": mid,
        "thread_id": str(message.get("thread_id") or ""),
        "thread_kind": thread_kind,
        "sender_id": sender_visible,
        "sender_display": display,
        "anonymous": anonymous,
        "message_type": str(message.get("message_type") or ""),
        "content": text,
        "created_at": issued_at,
    }
    content_digest = digest(core)
    is_sender = identities_match(actor, sender)
    is_public = thread_kind == "PUBLIC"
    holds = bool(not is_public and "PM_PARTICIPANT" in bases) or bool(is_sender)
    source_group = (
        f"author:{sender if not anonymous else 'anonymous:' + str(message.get('thread_id') or '')}"
    )
    snapshot = {
        "schema": "news_evidence.chat_message.v1",
        "kind": "chat_message",
        **core,
        "source_group": source_group,
        "assertion_only": True,
        "not_a_fact": True,
        "assertion": {
            "declared_by": sender_visible,
            "declared_display": display,
            "text": text,
            "declared_at": issued_at,
            "assertion_only": True,
        },
    }
    return {
        "kind": "chat_message",
        "evidence_key": f"chat:{mid}",
        "version_id": mid,
        "content_digest": content_digest,
        "text_digest": sha256_hex(text),
        "source_group": source_group,
        "source_group_source": "derived",
        "visibility_class": "PUBLIC" if is_public else "PRIVATE",
        "assertion_only": True,
        "permissions": permission_map(
            read=True,
            hold=holds,
            public_disclosure=bool(is_public or (is_sender and not anonymous)),
            resale=False,
        ),
        "permission_basis": bases,
        "obtained_at": issued_at,
        "delivered_at": None,
        "disclosed_at": issued_at if is_public else None,
        "recorded_at": issued_at,
        "snapshot": snapshot,
        "origin": {
            "kind": "chat",
            "thread_id": str(message.get("thread_id") or ""),
            "thread_kind": thread_kind,
            "sender_id": sender_visible,
            "origin_author": sender if not anonymous else None,
        },
    }


# ---------------------------------------------------------------------------
# Recorded declarations ("someone said X at T" - never a fact)
# ---------------------------------------------------------------------------


def declaration_digest(
    *, declared_by: str, recorded_by: str, text: str, declared_at: str, subject_ref: str | None, source_ref: str | None
) -> str:
    return digest(
        {
            "kind": "declaration",
            "declared_by": normalize_identity(declared_by),
            "recorded_by": normalize_identity(recorded_by),
            "text": str(text),
            "declared_at": iso(declared_at),
            "subject_ref": subject_ref or None,
            "source_ref": source_ref or None,
        }
    )


def declaration_item(declaration: Mapping[str, Any]) -> dict[str, Any]:
    """Build the evidence item view for a persisted declaration record."""
    did = str(declaration.get("declaration_id") or "")
    declared_by = normalize_identity(declaration.get("declared_by"))
    recorded_by = normalize_identity(declaration.get("recorded_by"))
    text = str(declaration.get("text") or "")
    declared_at = iso(declaration.get("declared_at"))
    dhash = str(declaration.get("digest") or "")
    core = {
        "kind": "declaration",
        "declaration_id": did,
        "declared_by": declared_by,
        "recorded_by": recorded_by,
        "text": text,
        "declared_at": declared_at,
        "subject_ref": declaration.get("subject_ref"),
        "source_ref": declaration.get("source_ref"),
        "declaration_digest": dhash,
    }
    content_digest = digest(core)
    source_group = f"author:{declared_by or recorded_by}"
    snapshot = {
        "schema": "news_evidence.declaration.v1",
        "kind": "declaration",
        **core,
        "source_group": source_group,
        "assertion_only": True,
        "not_a_fact": True,
        "assertion": {
            "declared_by": declared_by,
            "text": text,
            "declared_at": declared_at,
            "recorded_by": recorded_by,
            "assertion_only": True,
        },
    }
    return {
        "kind": "declaration",
        "evidence_key": f"declaration:{did}",
        "version_id": did,
        "content_digest": content_digest,
        "text_digest": sha256_hex(text),
        "source_group": source_group,
        "source_group_source": "derived",
        "visibility_class": "PRIVATE",
        "assertion_only": True,
        "permissions": permission_map(
            read=True,
            hold=True,
            public_disclosure=True,
            resale=False,
        ),
        "permission_basis": ["DECLARANT", "RECORDER"],
        "obtained_at": declared_at,
        "delivered_at": None,
        "disclosed_at": None,
        "recorded_at": declared_at,
        "snapshot": snapshot,
        "origin": {
            "kind": "declaration",
            "declared_by": declared_by,
            "recorded_by": recorded_by,
            "origin_author": declared_by,
        },
    }


def resolve_declaration_ref(actor: object, *, declaration_id: str | None = None) -> dict[str, Any]:
    """Resolve a recorded declaration the actor declared or recorded."""
    did = str(declaration_id or "").strip()
    if not did:
        raise EvidenceError(STATUS_INVALID, "declaration_id is required")
    from ifrontier.infra.sqlite import news_evidence as evidence_db

    if not news_evidence_schema_status()["schema_ready"]:
        raise EvidenceError(STATUS_UNAVAILABLE, "news_evidence_schema_not_initialized")
    declaration = evidence_db.get_declaration(did)
    if declaration is None:
        raise EvidenceError(STATUS_UNAUTHORIZED, "declaration not accessible")
    if not (
        identities_match(actor, declaration.get("declared_by"))
        or identities_match(actor, declaration.get("recorded_by"))
    ):
        raise EvidenceError(STATUS_UNAUTHORIZED, "declaration not accessible")
    return declaration_item(declaration)


# ---------------------------------------------------------------------------
# Source re-verification (trace_pack)
# ---------------------------------------------------------------------------
