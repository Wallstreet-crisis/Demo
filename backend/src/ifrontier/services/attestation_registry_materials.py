"""Attestation working papers (materials), visibility, requests and investigation triggers."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Iterable, Mapping, Sequence
from uuid import uuid4

from ifrontier.services.account_authority import normalize_identity
from ifrontier.infra.sqlite import attestations as store
from ifrontier.services.attestation_registry_common import (
    AttestationConflictError,
    AttestationStateError,
    AttestationValidationError,
    CASE_AWAITING_MATERIAL,
    CASE_OPEN,
    CASE_UNDER_REVIEW,
    MATERIAL_CASE_PARTIES,
    MATERIAL_VISIBILITIES,
    MODE_EXCEPTION,
    _CASE_TERMINAL_STATES,
    _MATERIAL_JSON,
    _atomic_write,
    _bool_value,
    _canonical,
    _decode,
    _deny,
    _digest,
    _identity_in,
    _int_value,
    _iso,
    _json_mapping,
    _load_case,
    _load_material,
    _load_service,
    _now,
    _parse_dt,
    _str_list,
    same_identity,
)
from ifrontier.services.attestation_registry_terms import _DEFAULT_MATERIAL_WAIT
from ifrontier.services.attestation_registry_views import _case_is_readable, material_readable_by


class _MaterialRegistryMixin:
    """Versioned, visibility-scoped working papers and material/investigation requests."""

    def _authorized_submitter(self, actor: object, case: Mapping[str, Any], service: Mapping[str, Any] | None, reviewer: Mapping[str, Any] | None) -> bool:
        if _case_is_readable(actor, case, service=service, reviewer=reviewer):
            return True
        policy = case.get("policy") if isinstance(case.get("policy"), Mapping) else {}
        allowed = policy.get("allowed_material_submitters") or []
        return bool(_identity_in(actor, allowed))

    @staticmethod
    def _material_source(actor: object, case: Mapping[str, Any], service: Mapping[str, Any] | None, reviewer: Mapping[str, Any] | None) -> str:
        if same_identity(actor, case.get("client_id")):
            return "CLIENT"
        if same_identity(actor, case.get("subject_id")):
            return "SUBJECT"
        if service and (same_identity(actor, service.get("controller_id")) or same_identity(actor, service.get("service_id"))):
            return "AGENCY"
        if reviewer and (same_identity(actor, reviewer.get("controller_id")) or same_identity(actor, reviewer.get("service_id"))):
            return "REVIEWER"
        return "THIRD_PARTY"

    def _normalize_material_content(self, content: Any, text: Any) -> tuple[dict[str, Any], str]:
        body = _json_mapping(content, name="content")
        text_value = str(text or "").strip()
        try:
            _canonical({"text": text_value, "content": body})
        except (TypeError, ValueError) as exc:
            raise AttestationValidationError("material content must be JSON-serialisable") from exc
        return body, text_value

    def submit_material(
        self,
        *,
        case_id: str,
        actor_id: str,
        title: str,
        text: str = "",
        content: Mapping[str, Any] | None = None,
        visibility: str | None = None,
        authorized_readers: Sequence[str] | None = None,
        replaces_material_id: str | None = None,
        request_key: str | None = None,
        period_index: int | None = None,
        related_ref: str | None = None,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Submit a versioned working paper within its authorised scope.

        Raw materials are never public: visibility is one of ``CASE_PARTIES``
        (default), ``SERVICE_ONLY``, ``REVIEWER_ONLY`` or ``PRIVATE``.  A
        retry with the same ``request_key`` and identical content is
        idempotent; the same key with different content is a conflict.
        Submitting a material to an exception-mode case with a trigger flag
        (or non-empty signals, unless explicitly disabled) only marks the
        trigger; the adapter runs from the scheduler.
        """
        store.ensure_schema()
        now_dt = _now(now)
        now_iso = _iso(now_dt)
        case = _load_case(case_id)
        if case is None:
            _deny()
        service = _load_service(case["service_id"])
        reviewer = _load_service(case.get("reviewer_service_id")) if case.get("reviewer_service_id") else None
        if not self._authorized_submitter(actor_id, case, service, reviewer):
            _deny()
        if str(case.get("status")) in _CASE_TERMINAL_STATES:
            raise AttestationStateError(f"case in status {case['status']} no longer accepts materials")
        title_value = str(title or "").strip()
        if not title_value:
            raise AttestationValidationError("title is required")
        body, text_value = self._normalize_material_content(content, text)
        vis = str(visibility or MATERIAL_CASE_PARTIES).strip().upper()
        if vis not in MATERIAL_VISIBILITIES:
            raise AttestationValidationError(
                "material visibility must be CASE_PARTIES, SERVICE_ONLY, REVIEWER_ONLY or PRIVATE; "
                "public disclosure is only via disclose_statement"
            )
        readers = [normalize_identity(v) for v in _str_list(authorized_readers, name="authorized_readers")]
        digest = _digest({"title": title_value, "text": text_value, "content": body})
        rkey = str(request_key or "").strip() or None
        digest_key = _digest(
            {
                "title": title_value,
                "text": text_value,
                "content": body,
                "visibility": vis,
                "readers": readers,
                "replaces": replaces_material_id,
            }
        )
        with _atomic_write():
            case = _load_case(case_id)
            if rkey:
                existing_rows = store.list_rows(
                    store.TABLE_MATERIALS,
                    where="case_id = ? AND request_key = ?",
                    params=(case_id, rkey),
                    limit=1,
                )
                if existing_rows:
                    existing = _decode(existing_rows[0], _MATERIAL_JSON)
                    if str(existing.get("request_digest")) != digest_key:
                        raise AttestationConflictError(
                            "request_key was already used for a different material submission"
                        )
                    return {
                        "material_id": existing["material_id"],
                        "status": existing["status"],
                        "material": self._material_meta(existing),
                        "idempotent": True,
                    }
            root_id = str(uuid4())
            version = 1
            replaced = None
            if replaces_material_id:
                replaced = _load_material(replaces_material_id)
                if replaced is None or replaced["case_id"] != case_id:
                    raise AttestationValidationError("replaced material does not belong to this case")
                if str(replaced.get("status")) != "ACTIVE":
                    raise AttestationStateError("only an active material version can be replaced")
                root_id = replaced["root_material_id"]
                version = int(replaced.get("version") or 1) + 1
            material_id = str(uuid4())
            source = self._material_source(actor_id, case, service, reviewer)
            row = {
                "material_id": material_id,
                "case_id": case_id,
                "root_material_id": root_id,
                "version": version,
                "submitted_by": normalize_identity(actor_id),
                "submitted_at": now_iso,
                "received_at": now_iso,
                "source": source,
                "title": title_value,
                "text": text_value,
                "content_json": body,
                "digest": digest,
                "visibility": vis,
                "authorized_readers_json": readers,
                "replaces_material_id": replaces_material_id,
                "status": "ACTIVE",
                "related_ref": (str(related_ref).strip() if related_ref else None),
                "period_index": int(period_index) if period_index is not None else None,
                "request_key": rkey,
                "request_digest": digest_key if rkey else None,
                "origin": "CASE",
                "challenge_id": None,
            }
            store.insert_row(store.TABLE_MATERIALS, row)
            if replaced is not None:
                store.update_row(
                    store.TABLE_MATERIALS, "material_id", replaced["material_id"], {"status": "SUPERSEDED"}
                )
            case_updates: dict[str, Any] = {}
            if str(case.get("status")) == CASE_AWAITING_MATERIAL and _parse_dt(
                case.get("material_requested_at") or case["opened_at"]
            ) <= now_dt:
                case_updates["status"] = CASE_UNDER_REVIEW
                case_updates["status_reason"] = "material supplement received"
            if str(case.get("mode")) == MODE_EXCEPTION and str(case.get("status")) == CASE_OPEN:
                signals = body.get("signals")
                trigger = _bool_value(body.get("trigger"), default=bool(_str_list(signals)))
                if trigger and _parse_dt(case.get("observation_start"), name="observation_start") <= now_dt:
                    case_updates["triggered_at"] = now_iso
                    case_updates["trigger_reason"] = str(body.get("trigger_reason") or "material signal")
                    case_updates["status"] = CASE_UNDER_REVIEW
            if case_updates:
                store.update_row(store.TABLE_CASES, "case_id", case_id, case_updates)
            self._emit(
                "attestation.material_submitted",
                actor_id=actor_id,
                payload={
                    "material_id": material_id,
                    "case_id": case_id,
                    "version": version,
                    "digest": digest,
                    "visibility": vis,
                    "source": source,
                    "replaces_material_id": replaces_material_id,
                },
                now=now_dt,
            )
            material = _load_material(material_id)
        return {
            "material_id": material_id,
            "status": "ACTIVE",
            "material": self._material_meta(material),
            "idempotent": False,
        }

    def _material_meta(self, material: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "material_id": material["material_id"],
            "case_id": material["case_id"],
            "root_material_id": material["root_material_id"],
            "version": int(material.get("version") or 1),
            "title": material["title"],
            "submitted_by": material["submitted_by"],
            "submitted_at": material["submitted_at"],
            "source": material["source"],
            "visibility": material["visibility"],
            "authorized_readers": list(material.get("authorized_readers") or []),
            "status": material["status"],
            "digest": material["digest"],
            "replaces_material_id": material.get("replaces_material_id"),
            "related_ref": material.get("related_ref"),
            "period_index": material.get("period_index"),
            "origin": material.get("origin"),
            "challenge_id": material.get("challenge_id"),
        }

    def _material_view(self, material: Mapping[str, Any]) -> dict[str, Any]:
        view = self._material_meta(material)
        view["text"] = material.get("text") or ""
        view["content"] = dict(material.get("content") or {})
        return view

    def get_material(
        self, observer_id: str | None = None, material_id: str | None = None, *, as_of: object | None = None
    ) -> dict[str, Any]:
        """Read one working paper; unauthorised and missing ids are indistinguishable."""
        store.ensure_schema(readonly=True)
        material = _load_material(material_id)
        if material is None:
            _deny()
        case = _load_case(material["case_id"])
        if case is None:
            _deny()
        service = _load_service(case["service_id"])
        reviewer = _load_service(case.get("reviewer_service_id")) if case.get("reviewer_service_id") else None
        if not material_readable_by(observer_id, material, case, service=service, reviewer=reviewer, as_of=as_of):
            _deny()
        return self._material_view(material)

    def list_materials(
        self,
        observer_id: str | None = None,
        case_id: str | None = None,
        *,
        as_of: object | None = None,
        include_content: bool = False,
    ) -> list[dict[str, Any]]:
        store.ensure_schema(readonly=True)
        case = _load_case(case_id)
        if case is None:
            _deny()
        service = _load_service(case["service_id"])
        reviewer = _load_service(case.get("reviewer_service_id")) if case.get("reviewer_service_id") else None
        if not _case_is_readable(observer_id, case, service=service, reviewer=reviewer):
            _deny()
        out: list[dict[str, Any]] = []
        for material in self._material_rows_for_case(case_id):
            if not material_readable_by(observer_id, material, case, service=service, reviewer=reviewer, as_of=as_of):
                continue
            out.append(self._material_view(material) if include_content else self._material_meta(material))
        return out

    def materials_for_reader(
        self,
        *,
        case: Mapping[str, Any],
        reader_id: object,
        as_of: object | None = None,
        include_superseded: bool = False,
        origins: Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Internal helper: full materials the acting service/reviewer may read."""
        service = _load_service(case["service_id"])
        reviewer = _load_service(case.get("reviewer_service_id")) if case.get("reviewer_service_id") else None
        origin_filter = {str(o).upper() for o in origins} if origins is not None else None
        when = _now(as_of) if as_of is not None else _now()
        out: list[dict[str, Any]] = []
        for material in self._material_rows_for_case(case["case_id"]):
            if not include_superseded and str(material.get("status")) != "ACTIVE":
                continue
            if origin_filter is not None and str(material.get("origin") or "CASE").upper() not in origin_filter:
                continue
            if not material_readable_by(reader_id, material, case, service=service, reviewer=reviewer, as_of=when):
                continue
            out.append(material)
        return out

    def request_materials(
        self,
        *,
        case_id: str,
        actor_id: str,
        message: str = "",
        wait_seconds: int | None = None,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Service asks for one supplement; case moves to ``AWAITING_MATERIAL``."""
        store.ensure_schema()
        now_dt = _now(now)
        now_iso = _iso(now_dt)
        case = _load_case(case_id)
        if case is None:
            _deny()
        service = _load_service(case["service_id"])
        if service is None or not self._service_operator(actor_id, service):
            _deny()
        status = str(case.get("status"))
        if status not in {CASE_OPEN, CASE_UNDER_REVIEW}:
            raise AttestationStateError(f"case in status {status} cannot request materials")
        policy = case.get("policy") or {}
        default_wait = int(policy.get("material_wait_seconds") or _DEFAULT_MATERIAL_WAIT)
        wait = default_wait if wait_seconds is None else _int_value(wait_seconds, name="wait_seconds", default=0)
        wait_until = _iso(now_dt + timedelta(seconds=max(0, wait)))
        with _atomic_write():
            store.update_row(
                store.TABLE_CASES,
                "case_id",
                case_id,
                {
                    "status": CASE_AWAITING_MATERIAL,
                    "status_reason": str(message or "materials requested"),
                    "material_requests": int(case.get("material_requests") or 0) + 1,
                    "material_requested_at": now_iso,
                    "material_wait_until": wait_until,
                },
            )
            self._emit(
                "attestation.material_requested",
                actor_id=actor_id,
                payload={"case_id": case_id, "message": str(message or ""), "wait_until": wait_until},
                now=now_dt,
            )
        updated = _load_case(case_id)
        return {
            "case_id": case_id,
            "status": CASE_AWAITING_MATERIAL,
            "case": self._case_view(updated, claims=self._claim_rows_for_case(case_id)),
            "idempotent": False,
        }

    def request_investigation(
        self,
        *,
        case_id: str,
        actor_id: str,
        reason: str = "",
        now: object | None = None,
    ) -> dict[str, Any]:
        """Exception-mode trigger from a case party (or the service operator)."""
        store.ensure_schema()
        now_dt = _now(now)
        now_iso = _iso(now_dt)
        case = _load_case(case_id)
        if case is None:
            _deny()
        service = _load_service(case["service_id"])
        reviewer = _load_service(case.get("reviewer_service_id")) if case.get("reviewer_service_id") else None
        if not _case_is_readable(actor_id, case, service=service, reviewer=reviewer):
            _deny()
        if str(case.get("mode")) != MODE_EXCEPTION:
            raise AttestationValidationError("investigation requests are only defined for EXCEPTION-mode cases")
        if str(case.get("status")) in _CASE_TERMINAL_STATES:
            raise AttestationStateError(f"case in status {case['status']} no longer accepts investigation requests")
        with _atomic_write():
            updates: dict[str, Any] = {
                "triggered_at": now_iso,
                "trigger_reason": str(reason or "investigation requested"),
            }
            if str(case.get("status")) == CASE_OPEN:
                updates["status"] = CASE_UNDER_REVIEW
            store.update_row(store.TABLE_CASES, "case_id", case_id, updates)
            self._emit(
                "attestation.investigation_requested",
                actor_id=actor_id,
                payload={"case_id": case_id, "reason": str(reason or "")},
                now=now_dt,
            )
        updated = _load_case(case_id)
        return {"case_id": case_id, "status": updated["status"], "triggered_at": now_iso, "idempotent": False}
