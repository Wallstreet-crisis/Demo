"""Evidence-based credit-history read model (P5, design 18 E01 §8-§10).

Public entry points
-------------------
``CreditHistoryService.get_credit_history(observer_id, subject_id, ...)``
``CreditHistoryService.get_guarantee_disclosure(observer_id, subject_id, ...)``
``build_credit_history(...)`` / ``get_guarantee_disclosure(...)`` (convenience).

The module is strictly read-only: no table/event writes, no adapter or model
calls, no credit score/ranking/good-bad label/default probability.  It returns
neutral source-linked records, explicit coverage/unknowns, and separated
guarantee layers (registered / observer-authorised disclosure / public
disclosure / broadcast).

Observer and scope
------------------
* ``observer_id=None`` is the trusted internal path (same convention as the
  attestation service) and is never an HTTP entry point.
* ``observer_id="public"`` or ``scope="PUBLIC"`` forces public-only records.
* An observer with no additional entitlement gets exactly the public view; the
  response never reveals whether non-public records exist.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime
from typing import Any, Mapping, Sequence

from ifrontier.infra.sqlite import credit_history_read as reader
from ifrontier.services.attestation_world import is_schema_not_initialized_error
from ifrontier.services import credit_history_summary as summary
from ifrontier.services import credit_history_views as views
from ifrontier.services.attestation_services import AttestationService
from ifrontier.services.credit_history_collect import (
    _case_roles,
    _collect_authorized,
    _collect_public,
)
from ifrontier.services.credit_history_guarantees import _build_guarantees
from ifrontier.services.credit_history_core import (
    DEFAULT_LIMIT,
    GENERIC_NOT_FOUND,
    GUARANTEE_SCHEMA,
    MAX_LIMIT,
    CreditHistoryError,
    CreditHistoryNotFoundError,
    CreditHistoryValidationError,
    _base_subject,
    _initialization_caveats,
    _initialization_status,
    _is_public_observer,
    _iso,
    _linked_profiles,
    _resolve_as_of,
    _resolve_subject,
    _service_directory,
    _service_status_map,
    _uninitialized_access,
)
from ifrontier.services.game_time import economic_now

# ---------------------------------------------------------------------------
# Cursor / pagination
# ---------------------------------------------------------------------------


def _encode_cursor(offset: int, as_of_iso: str) -> str:
    raw = json.dumps({"v": 1, "o": int(offset), "a": as_of_iso}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: object) -> dict[str, Any]:
    text = str(cursor or "").strip()
    if not text:
        raise CreditHistoryValidationError("cursor is empty")
    try:
        padded = text + "=" * (-len(text) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - invalid opaque cursor
        raise CreditHistoryValidationError("cursor is invalid") from exc
    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise CreditHistoryValidationError("cursor is invalid")
    offset = payload.get("o")
    as_of = payload.get("a")
    if not isinstance(offset, int) or offset < 0 or not isinstance(as_of, str) or views.parse_iso(as_of) is None:
        raise CreditHistoryValidationError("cursor is invalid")
    return {"offset": offset, "as_of": as_of}


def _resolve_pagination(
    *,
    as_of: object | None,
    as_of_basis: str,
    limit: object,
    cursor: object | None,
    offset: object,
) -> tuple[datetime, str, str, int, int]:
    cursor_data = _decode_cursor(cursor) if cursor else None
    if cursor_data is not None:
        if as_of is not None:
            requested, _basis = _resolve_as_of(as_of)
            if _iso(requested) != _iso(views.parse_iso(cursor_data["as_of"])):
                raise CreditHistoryValidationError("cursor as_of does not match the requested as_of")
            as_of_dt = requested
            basis = "explicit"
        else:
            as_of_dt = views.parse_iso(cursor_data["as_of"])
            basis = "cursor_as_of"
        try:
            offset_value = int(offset or 0)
        except (TypeError, ValueError) as exc:
            raise CreditHistoryValidationError("offset must be a non-negative integer") from exc
        if offset_value not in {0, cursor_data["offset"]}:
            raise CreditHistoryValidationError("offset conflicts with cursor")
        if offset_value == 0:
            offset_value = cursor_data["offset"]
    else:
        as_of_dt, basis = _resolve_as_of(as_of) if as_of is not None else (economic_now(), as_of_basis)
        try:
            offset_value = int(offset or 0)
        except (TypeError, ValueError) as exc:
            raise CreditHistoryValidationError("offset must be a non-negative integer") from exc
        if offset_value < 0:
            raise CreditHistoryValidationError("offset must be a non-negative integer")
    try:
        limit_value = int(limit)
    except (TypeError, ValueError) as exc:
        raise CreditHistoryValidationError("limit must be an integer between 1 and 500") from exc
    if limit_value < 1 or limit_value > MAX_LIMIT:
        raise CreditHistoryValidationError(f"limit must be between 1 and {MAX_LIMIT}")
    return as_of_dt, _iso(as_of_dt), basis, limit_value, offset_value


# ---------------------------------------------------------------------------
# Result assembly
# ---------------------------------------------------------------------------


def _empty_subject(subject_id: object) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve a subject without reading any room table (uninitialised room)."""
    subject = _resolve_subject(subject_id, {})
    return subject, _base_subject(subject, [], {})


def _assemble_result(
    *,
    subject_base: Mapping[str, Any],
    records: Sequence[Mapping[str, Any]],
    as_of_dt: datetime,
    as_of_iso: str,
    as_of_basis: str,
    effective_scope: str,
    access_basis: str,
    public_only: bool,
    sources_checked: Sequence[str],
    sources_not_visible: Sequence[str],
    guarantees: Mapping[str, Any],
    limit: int,
    offset: int,
    company_state_public: Mapping[str, Any] | None = None,
    initialization: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    all_records = summary.sort_records(records)
    total = len(all_records)
    page_records = all_records[offset : offset + limit]
    has_more = offset + limit < total
    next_cursor = _encode_cursor(offset + limit, as_of_iso) if has_more else None

    subject = dict(subject_base)
    base_roles = set(subject.pop("_base_roles", []) or [])
    observed_roles: set[str] = set(base_roles)
    for record in all_records:
        for token in str(record.get("subject_role") or "").split(","):
            text = token.strip()
            if text:
                observed_roles.add(text)
    subject["roles"] = sorted(observed_roles)
    if subject.get("kind") == "company":
        subject["company_state_public"] = dict(company_state_public) if company_state_public else {"status": "none_visible", "audience": "public"}

    counts = summary.coverage_counts(all_records)
    summary_block = summary.summarize_records(all_records)
    unknowns = summary.build_unknowns(
        all_records,
        public_only=public_only,
        has_contracts=any(r.get("category") == "contracts" for r in all_records),
    )
    caveats = summary.build_caveats(public_only=public_only, subject_kind=str(subject.get("kind") or "user"))
    caveats.extend(caveat for caveat in _initialization_caveats(initialization) if caveat not in caveats)
    sources_not_initialized = list((initialization or {}).get("sources_not_initialized") or [])
    coverage = {
        "scope": effective_scope,
        "public_only": bool(public_only),
        "access_basis": access_basis,
        "sources_checked": list(sources_checked),
        "sources_not_available_to_observer": list(sources_not_visible),
        "sources_not_initialized": sources_not_initialized,
        "visible_record_count": total,
        "pending_or_not_yet_due_count": counts["pending_or_not_yet_due_count"],
        "unverified_or_procedural_count": counts["unverified_or_procedural_count"],
        "cause_not_disclosed_count": counts["cause_not_disclosed_count"],
        "cause_unknown_count": counts["cause_unknown_count"],
        "not_authorized_record_count": "unknown",
        "complete": False,
        "complete_reason": (
            "This view is always a partial record: unregistered/off-registry obligations, records outside the observer's entitlement, "
            "unapproved company facts and intent/motive are not covered. Absence of visible adverse records does not establish absence of risk."
        ),
        "as_of": as_of_iso,
        "as_of_basis": as_of_basis,
        "as_of_boundary": "records whose authorising/occurrence timestamp is <= as_of are included; later records, outcomes and disclosures are excluded",
    }
    return {
        "schema": summary.SCHEMA,
        "subject": subject,
        "as_of": as_of_iso,
        "view": {
            "scope": effective_scope,
            "access_basis": access_basis,
            "public_only": bool(public_only),
            "observer_scoped": True,
            "room": "current room only",
        },
        "coverage": coverage,
        "summary": summary_block,
        "guarantees": dict(guarantees),
        "unknowns": unknowns,
        "caveats": caveats,
        "initialization": dict(initialization or {}),
        "records": page_records,
        "page": {
            "limit": int(limit),
            "offset": int(offset),
            "returned": len(page_records),
            "total_visible": total,
            "has_more": has_more,
            "next_cursor": next_cursor,
            "cursor_basis": "offset+as_of",
        },
    }


def _public_sources_not_visible() -> list[str]:
    return [
        "non_public_attestation_cases",
        "private_statements_materials_and_challenges",
        "attestation_payments",
        "attestation_bond_reservations",
        "contracts_and_ledger_entries",
        "unapproved_company_facts",
        "off_registry_obligations",
        "news_mentions_not_indexed_as_obligations",
    ]


def _authorized_sources_not_visible() -> list[str]:
    return [
        "records_outside_observer_entitlement",
        "unapproved_company_facts_and_evidence",
        "off_registry_obligations",
        "news_mentions_not_indexed_as_obligations",
    ]


def _guarantee_disclosure_result(
    *,
    subject: Mapping[str, Any],
    subject_base: Mapping[str, Any],
    as_of_iso: str,
    public_only: bool,
    access_basis: str,
    selection: Mapping[str, Any],
    guarantees: Mapping[str, Any],
    initialization: Mapping[str, Any] | None,
) -> dict[str, Any]:
    caveats = list(summary.PUBLIC_CAVEATS if public_only else []) + list(guarantees.get("caveats") or [])
    caveats.extend(caveat for caveat in _initialization_caveats(initialization) if caveat not in caveats)
    return {
        "schema": GUARANTEE_SCHEMA,
        "subject": {
            "subject_id": subject["canonical"],
            "kind": subject["kind"],
            "display_name": subject_base.get("display_name"),
            "linked_identities": subject_base.get("linked_identities", []),
        },
        "as_of": as_of_iso,
        "view": {
            "scope": "PUBLIC" if public_only else ("INTERNAL" if access_basis == "internal" else "OBSERVER_ENTITLED"),
            "public_only": bool(public_only),
            "access_basis": access_basis,
            "observer_scoped": True,
        },
        "selection": dict(selection),
        "guarantees": dict(guarantees),
        "unknowns": [
            {
                "id": "intent_or_motive",
                "status": "not_determined",
                "note": "Intentional deception/fraud and other motives are not inferred from guarantee records or missing records.",
            },
            {
                "id": "total_exposure",
                "status": "unknown",
                "note": "Registered/declared guarantee figures cover only recorded attestation cases; free-form contracts, off-registry obligations and future liabilities are not bounded here.",
            },
            {
                "id": "not_authorized_record_count",
                "status": "unknown",
                "note": "This disclosure never reveals whether additional guarantees or reservations outside the selection/entitlement exist.",
            },
        ],
        "caveats": caveats,
        "initialization": dict(initialization or {}),
    }


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class CreditHistoryService:
    """Read-only credit-history and guarantee-disclosure query facade."""

    def __init__(self, attestation: AttestationService | None = None) -> None:
        # Never register the default world from a read-model constructor.
        self._attestation = attestation or AttestationService(ensure_defaults=False)

    # -- shared setup --------------------------------------------------
    def _prepare(self, subject_id: object, as_of_dt: datetime) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
        services = _service_directory(self._attestation, as_of_dt)
        subject = _resolve_subject(subject_id, services)
        linked_profiles = _linked_profiles(subject, services, as_of_dt)
        linked_ids = {str(p.get("service_id") or "").lower() for p in linked_profiles}
        events = reader.load_service_events(linked_ids) if linked_ids and reader.table_exists("events") else []
        events_by_sid: dict[str, list[dict[str, Any]]] = {}
        for event in events:
            payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
            sid = str(payload.get("service_id") or "").strip().lower()
            if sid:
                events_by_sid.setdefault(sid, []).append(event)
        statuses = _service_status_map(linked_profiles, events, as_of_dt)
        subject_base = _base_subject(subject, linked_profiles, statuses)
        return subject, subject_base, linked_profiles, statuses, events_by_sid, []

    def _uninitialized_view(
        self,
        *,
        subject_id: object,
        observer_id: str | None,
        public_observer: bool,
        as_of_dt: datetime,
        as_of_iso: str,
        as_of_basis: str,
        initialization: Mapping[str, Any],
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        """Empty, non-leaking result for a room without the attestation schema."""
        _subject, subject_base = _empty_subject(subject_id)
        if public_observer:
            public_only = True
            observer_scope = "PUBLIC"
            access_basis = "public_only"
        else:
            has_entitlement, is_self_or_operator = _uninitialized_access(observer_id, _subject)
            public_only = not has_entitlement
            if public_only:
                observer_scope = "PUBLIC"
                access_basis = "public_only"
            else:
                observer_scope = "INTERNAL" if observer_id is None else "OBSERVER_ENTITLED"
                access_basis = "internal" if observer_id is None else (
                    "self_or_operator" if is_self_or_operator else "party_entitlement"
                )
        guarantees = _build_guarantees(
            subject=_subject,
            linked_profiles=[],
            statuses={},
            guarantee_cases=[],
            operator_view=False,
            bond_capacity=[],
            public_only=public_only,
            visible_contract_count=0,
            as_of_iso=as_of_iso,
        )
        return _assemble_result(
            subject_base=subject_base,
            records=[],
            as_of_dt=as_of_dt,
            as_of_iso=as_of_iso,
            as_of_basis=as_of_basis,
            effective_scope=observer_scope,
            access_basis=access_basis,
            public_only=public_only,
            sources_checked=[],
            sources_not_visible=(
                _public_sources_not_visible() if public_only else _authorized_sources_not_visible()
            ),
            guarantees=guarantees,
            limit=limit,
            offset=offset,
            initialization=initialization,
        )

    # -- public view ---------------------------------------------------
    def _public_view(
        self,
        *,
        subject: Mapping[str, Any],
        subject_base: Mapping[str, Any],
        linked_profiles: Sequence[Mapping[str, Any]],
        statuses: Mapping[str, Mapping[str, Any]],
        events_by_sid: Mapping[str, Sequence[Mapping[str, Any]]],
        as_of_dt: datetime,
        as_of_iso: str,
        as_of_basis: str,
        limit: int,
        offset: int,
        collected: Mapping[str, Any] | None = None,
        initialization: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        linked_ids = {str(p.get("service_id") or "").lower() for p in linked_profiles}
        # ``collected`` lets the caller reuse the public collection it already
        # performed while checking observer entitlement; the public projection
        # itself is unchanged and still the only source for this view.
        public = (
            collected
            if collected is not None
            else _collect_public(
                self._attestation, subject, linked_profiles, statuses, events_by_sid,
                as_of_dt, as_of_iso, linked_ids,
            )
        )
        public_g = _build_guarantees(
            subject=subject,
            linked_profiles=linked_profiles,
            statuses=statuses,
            guarantee_cases=[],
            operator_view=False,
            bond_capacity=[],
            public_only=True,
            visible_contract_count=0,
            as_of_iso=as_of_iso,
        )
        sources = list(public["sources_checked"])
        if linked_profiles:
            sources.append("attestation_services(liability_limit_public_metadata)")
        return _assemble_result(
            subject_base=subject_base,
            records=public["records"],
            as_of_dt=as_of_dt,
            as_of_iso=as_of_iso,
            as_of_basis=as_of_basis,
            effective_scope="PUBLIC",
            access_basis="public_only",
            public_only=True,
            sources_checked=sources,
            sources_not_visible=_public_sources_not_visible(),
            guarantees=public_g,
            limit=limit,
            offset=offset,
            company_state_public=public.get("company_state_public"),
            initialization=initialization,
        )

    # -- main query ----------------------------------------------------
    def get_credit_history(
        self,
        observer_id: str | None,
        subject_id: str,
        *,
        as_of: object | None = None,
        scope: str = "AUTHORIZED",
        limit: int = DEFAULT_LIMIT,
        cursor: str | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Observer-scoped, as-of, paginated evidence-based credit history.

        ``observer_id=None`` is the trusted internal path; ``"public"`` or
        ``scope="PUBLIC"`` forces public-only data.  A well-formed but unknown
        subject returns an empty public view rather than an existence oracle.
        """
        if observer_id is not None and not str(observer_id).strip():
            raise CreditHistoryValidationError("observer_id must be a non-empty identity, 'public' or None")
        requested_scope = str(scope or "AUTHORIZED").strip().upper() or "AUTHORIZED"
        if requested_scope not in {"PUBLIC", "AUTHORIZED"}:
            raise CreditHistoryValidationError("scope must be PUBLIC or AUTHORIZED")
        as_of_dt, as_of_iso, as_of_basis, limit_value, offset_value = _resolve_pagination(
            as_of=as_of,
            as_of_basis="economic_clock",
            limit=limit,
            cursor=cursor,
            offset=offset,
        )
        initialization = _initialization_status(as_of_dt)
        public_observer = _is_public_observer(observer_id, requested_scope)
        if initialization["status"] == "not_initialized":
            return self._uninitialized_view(
                subject_id=subject_id,
                observer_id=observer_id,
                public_observer=public_observer,
                as_of_dt=as_of_dt,
                as_of_iso=as_of_iso,
                as_of_basis=as_of_basis,
                initialization=initialization,
                limit=limit_value,
                offset=offset_value,
            )
        subject, subject_base, linked_profiles, statuses, events_by_sid, _ = self._prepare(subject_id, as_of_dt)
        linked_ids = {str(p.get("service_id") or "").lower() for p in linked_profiles}

        if public_observer:
            return self._public_view(
                subject=subject,
                subject_base=subject_base,
                linked_profiles=linked_profiles,
                statuses=statuses,
                events_by_sid=events_by_sid,
                as_of_dt=as_of_dt,
                as_of_iso=as_of_iso,
                as_of_basis=as_of_basis,
                limit=limit_value,
                offset=offset_value,
                initialization=initialization,
            )

        # Collect public base + observer-entitled data.
        public = _collect_public(
            self._attestation, subject, linked_profiles, statuses, events_by_sid,
            as_of_dt, as_of_iso, linked_ids,
        )
        auth = _collect_authorized(
            self._attestation,
            observer_id,
            subject,
            linked_profiles,
            statuses,
            events_by_sid,
            as_of_dt,
            as_of_iso,
            linked_service_ids=linked_ids,
        )
        if not auth["has_entitlement"]:
            return self._public_view(
                subject=subject,
                subject_base=subject_base,
                linked_profiles=linked_profiles,
                statuses=statuses,
                events_by_sid=events_by_sid,
                as_of_dt=as_of_dt,
                as_of_iso=as_of_iso,
                as_of_basis=as_of_basis,
                limit=limit_value,
                offset=offset_value,
                collected=public,
                initialization=initialization,
            )

        merged: dict[str, dict[str, Any]] = {}
        for record in public["records"]:
            merged[str(record["record_id"])] = dict(record)
        for record in auth["records"]:
            merged[str(record["record_id"])] = dict(record)

        operator_view = bool(auth["operator_view"])
        guarantees = _build_guarantees(
            subject=subject,
            linked_profiles=linked_profiles,
            statuses=statuses,
            guarantee_cases=auth["guarantee_cases"],
            operator_view=operator_view,
            bond_capacity=auth["bond_capacity"],
            public_only=False,
            visible_contract_count=auth["contract_count"],
            as_of_iso=as_of_iso,
        )
        sources = list(public["sources_checked"]) + list(auth["sources_checked"])
        if linked_profiles:
            sources.append("attestation_services(liability_limit_public_metadata)")
        if operator_view and linked_ids and reader.table_exists("accounts"):
            sources.append("accounts_and_linked_ledger_entries(operator_authorised)")
        sources = list(dict.fromkeys(sources))
        effective_scope = "INTERNAL" if observer_id is None else "OBSERVER_ENTITLED"
        access_basis = "internal" if observer_id is None else ("self_or_operator" if auth["is_self_or_operator"] else "party_entitlement")
        return _assemble_result(
            subject_base=subject_base,
            records=list(merged.values()),
            as_of_dt=as_of_dt,
            as_of_iso=as_of_iso,
            as_of_basis=as_of_basis,
            effective_scope=effective_scope,
            access_basis=access_basis,
            public_only=False,
            sources_checked=sources,
            sources_not_visible=_authorized_sources_not_visible(),
            guarantees=guarantees,
            limit=limit_value,
            offset=offset_value,
            company_state_public=public.get("company_state_public"),
            initialization=initialization,
        )

    # -- guarantee disclosure (authorised selection / public layer) ----
    def get_guarantee_disclosure(
        self,
        observer_id: str | None,
        subject_id: str,
        *,
        case_ids: Sequence[str] | None = None,
        as_of: object | None = None,
    ) -> dict[str, Any]:
        """Authorised display of specific guarantees or a limited-scope summary.

        * ``case_ids`` given: every requested id must be a case the observer may
          read and that involves the subject; otherwise the same generic denial
          is returned for missing, unauthorised, future or unrelated ids.
        * ``case_ids`` omitted: all readable guarantees involving the subject for
          an entitled observer; public observers get the public guarantee layer.
        """
        if observer_id is not None and not str(observer_id).strip():
            raise CreditHistoryValidationError("observer_id must be a non-empty identity, 'public' or None")
        as_of_dt, as_of_basis = _resolve_as_of(as_of)
        as_of_iso = _iso(as_of_dt)
        initialization = _initialization_status(as_of_dt)
        public_observer = observer_id is not None and str(observer_id).strip().lower() == "public"

        if case_ids is not None:
            requested = [str(cid).strip() for cid in case_ids if str(cid or "").strip()]
            if not requested:
                raise CreditHistoryValidationError("case_ids must contain at least one case id")
            if public_observer:
                raise CreditHistoryNotFoundError(GENERIC_NOT_FOUND)
            if not initialization["schema_ready"]:
                # No attempts to read case rows or create schema; same generic
                # denial as a missing/unauthorised case (no existence probe).
                raise CreditHistoryNotFoundError(GENERIC_NOT_FOUND)

        if not initialization["schema_ready"]:
            subject, subject_base = _empty_subject(subject_id)
            if public_observer:
                public_only = True
                access_basis = "public_only"
                selection_mode = "PUBLIC_ONLY"
            else:
                has_entitlement, is_self_or_operator = _uninitialized_access(observer_id, subject)
                public_only = not has_entitlement
                if public_only:
                    access_basis = "public_only"
                    selection_mode = "PUBLIC_ONLY"
                else:
                    access_basis = "internal" if observer_id is None else (
                        "self_or_operator" if is_self_or_operator else "party_entitlement"
                    )
                    selection_mode = "ALL_READABLE_FOR_SUBJECT"
            selection = {
                "mode": selection_mode,
                "requested_case_ids": [],
                "included_case_ids": [],
                "scope_note": (
                    "Attestation schema is not initialized in this room; no guarantees, "
                    "reservations or case records are readable yet and other obligations "
                    "are not implied absent."
                ),
            }
            guarantees = _build_guarantees(
                subject=subject,
                linked_profiles=[],
                statuses={},
                guarantee_cases=[],
                operator_view=False,
                bond_capacity=[],
                public_only=public_only,
                visible_contract_count=0,
                as_of_iso=as_of_iso,
                selection_note=(
                    None
                    if public_only
                    else "Attestation schema is not initialized; no guarantees are readable yet."
                ),
            )
            return _guarantee_disclosure_result(
                subject=subject,
                subject_base=subject_base,
                as_of_iso=as_of_iso,
                public_only=public_only,
                access_basis=access_basis,
                selection=selection,
                guarantees=guarantees,
                initialization=initialization,
            )

        subject, subject_base, linked_profiles, statuses, events_by_sid, _ = self._prepare(subject_id, as_of_dt)
        linked_ids = {str(p.get("service_id") or "").lower() for p in linked_profiles}

        if case_ids is not None:
            for cid in requested:
                try:
                    case_view = self._attestation.get_case(observer_id, cid, as_of=as_of_iso)
                except Exception as exc:
                    if not isinstance(exc, ValueError) and not is_schema_not_initialized_error(exc):
                        raise
                    raise CreditHistoryNotFoundError(GENERIC_NOT_FOUND) from exc
                created = views.parse_iso(case_view.get("created_at") or case_view.get("opened_at"))
                if created is None or created > as_of_dt:
                    raise CreditHistoryNotFoundError(GENERIC_NOT_FOUND)
                if not _case_roles(case_view, subject, linked_ids):
                    raise CreditHistoryNotFoundError(GENERIC_NOT_FOUND)
            restrict = set(requested)
        else:
            restrict = None

        public = _collect_public(
            self._attestation, subject, linked_profiles, statuses, events_by_sid,
            as_of_dt, as_of_iso, linked_ids,
        )
        if public_observer:
            # A ``public`` observer is never an entitled private case/contract
            # reader; the public grant layer collected above is the whole
            # selection.  Skipping the authorised walk avoids enumerating every
            # case/contract only to deny it (output is identical).
            auth = {
                "has_entitlement": False,
                "guarantee_cases": [],
                "bond_capacity": [],
                "contract_count": 0,
                "operator_view": False,
                "readable_cases": [],
                "is_self_or_operator": False,
            }
        else:
            auth = _collect_authorized(
                self._attestation,
                observer_id,
                subject,
                linked_profiles,
                statuses,
                events_by_sid,
                as_of_dt,
                as_of_iso,
                linked_service_ids=linked_ids,
                restrict_case_ids=restrict,
                include_contracts=False,
            )
        entitled = bool(auth["has_entitlement"])
        if case_ids is not None and not entitled:
            raise CreditHistoryNotFoundError(GENERIC_NOT_FOUND)
        if case_ids is not None:
            included_ids = [str(c["case_id"]) for c in auth["guarantee_cases"]]
            if set(included_ids) != {cid for cid in restrict or set()}:
                # A requested case may have no guarantee data but is still a readable
                # case; include it explicitly so the selection matches the request.
                for cid in restrict or set():
                    if cid not in included_ids:
                        readable = next((c for c in auth["readable_cases"] if c["case_id"] == cid), None)
                        if readable is None:
                            raise CreditHistoryNotFoundError(GENERIC_NOT_FOUND)
                        included_ids.append(cid)
            selection = {
                "mode": "EXPLICIT_CASE_IDS",
                "requested_case_ids": list(requested),
                "included_case_ids": sorted(set(included_ids)),
                "scope_note": "Only the included cases are summarised; other cases, obligations and off-registry exposure are unknown and not implied absent.",
            }
            selection_note = "Explicitly requested case ids only; other guarantees are not included."
        elif public_observer or not entitled:
            selection = {
                "mode": "PUBLIC_ONLY",
                "requested_case_ids": [],
                "included_case_ids": [],
                "scope_note": "No case-level guarantees are public; only the public registration metadata and broadcast separation are shown.",
            }
            selection_note = None
        else:
            selection = {
                "mode": "ALL_READABLE_FOR_SUBJECT",
                "requested_case_ids": [],
                "included_case_ids": sorted({str(c["case_id"]) for c in auth["guarantee_cases"]}),
                "scope_note": "All recorded guarantees visible to this observer and linked to the subject at this cutoff; other cases/obligations remain outside coverage.",
            }
            selection_note = "Covers all guarantees visible to this observer for the subject; other cases/obligations are not implied absent."

        public_only = public_observer or (not entitled)
        operator_view = bool(not public_only and auth["operator_view"])
        access_basis = (
            "public_only"
            if public_only
            else ("internal" if observer_id is None else ("self_or_operator" if auth["is_self_or_operator"] else "party_entitlement"))
        )
        guarantees = _build_guarantees(
            subject=subject,
            linked_profiles=linked_profiles,
            statuses=statuses,
            guarantee_cases=[] if public_only else auth["guarantee_cases"],
            operator_view=operator_view,
            bond_capacity=[] if public_only else auth["bond_capacity"],
            public_only=public_only,
            visible_contract_count=0 if public_only else auth["contract_count"],
            as_of_iso=as_of_iso,
            selection_note=selection_note,
        )
        return _guarantee_disclosure_result(
            subject=subject,
            subject_base=subject_base,
            as_of_iso=as_of_iso,
            public_only=public_only,
            access_basis=access_basis,
            selection=selection,
            guarantees=guarantees,
            initialization=initialization,
        )


# ---------------------------------------------------------------------------
# Convenience functions
# ---------------------------------------------------------------------------


def build_credit_history(
    observer_id: str | None,
    subject_id: str,
    *,
    as_of: object | None = None,
    scope: str = "AUTHORIZED",
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    offset: int = 0,
    attestation: AttestationService | None = None,
) -> dict[str, Any]:
    return CreditHistoryService(attestation).get_credit_history(
        observer_id,
        subject_id,
        as_of=as_of,
        scope=scope,
        limit=limit,
        cursor=cursor,
        offset=offset,
    )


def get_guarantee_disclosure(
    observer_id: str | None,
    subject_id: str,
    *,
    case_ids: Sequence[str] | None = None,
    as_of: object | None = None,
    attestation: AttestationService | None = None,
) -> dict[str, Any]:
    return CreditHistoryService(attestation).get_guarantee_disclosure(
        observer_id, subject_id, case_ids=case_ids, as_of=as_of
    )


__all__ = [
    "GENERIC_NOT_FOUND",
    "GUARANTEE_SCHEMA",
    "CreditHistoryError",
    "CreditHistoryValidationError",
    "CreditHistoryNotFoundError",
    "CreditHistoryService",
    "build_credit_history",
    "get_guarantee_disclosure",
]
