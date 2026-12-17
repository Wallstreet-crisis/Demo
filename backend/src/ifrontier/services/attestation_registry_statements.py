"""Attestation statements: issuance, corrections, withdrawal, disclosure and reads."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence
from uuid import uuid4

from ifrontier.services.account_authority import normalize_identity
from ifrontier.infra.sqlite import attestations as store
from ifrontier.services.attestation_registry_common import (
    AttestationConflictError,
    AttestationStateError,
    AttestationValidationError,
    CASE_AWAITING_MATERIAL,
    CASE_AWAITING_SERVICE,
    CASE_CLOSED,
    CASE_ISSUED,
    CASE_OPEN,
    CASE_UNDER_REVIEW,
    CLAIM_ACTIVE,
    CLAIM_SUPERSEDED,
    CLAIM_WITHDRAWN,
    CONCLUSIONS,
    CONCLUSION_DEFAULT_PASS,
    CONCLUSION_FOUND,
    CONCLUSION_INCOMPLETE,
    CONCLUSION_INCONCLUSIVE,
    CONCLUSION_INSUFFICIENT,
    CONCLUSION_NOT_FOUND,
    CONCLUSION_NO_REPORT,
    KIND_CORRECTION,
    KIND_MISSING_REPORT,
    KIND_PERIOD_REPORT,
    STATEMENT_KINDS,
    _CLAIM_JSON,
    _atomic_write,
    _decode,
    _deny,
    _digest,
    _identity_in,
    _iso,
    _load_case,
    _load_claim,
    _load_material,
    _load_service,
    _now,
    _parse_dt,
    same_identity,
)
from ifrontier.services.attestation_registry_views import (
    _case_is_readable,
    case_claim_view,
    claim_as_of_status,
    claim_readable_by,
    public_claim_view,
)


class _StatementRegistryMixin:
    """Immutable structured statements, append-only corrections and as-of reads."""

    def _create_claim(
        self,
        case: Mapping[str, Any],
        *,
        decision_key: str | None,
        statement_kind: str,
        conclusion: str,
        issued_at_iso: str,
        issued_dt: datetime,
        investigated: bool = True,
        period_index: int | None = None,
        observation_start: str | None = None,
        observation_end: str | None = None,
        basis: Mapping[str, Any] | None = None,
        evidence_refs: Sequence[str] | None = None,
        public_summary: str = "",
        signer_id: str | None = None,
        issuer_id: str | None = None,
        request_key: str | None = None,
        request_digest: str | None = None,
        supersedes_claim_id: str | None = None,
        corrects_claim_id: str | None = None,
        decision_id: str | None = None,
        challengeable_until: str | None = None,
        valid_until: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Insert a root or correction claim atomically (idempotent by key)."""
        if conclusion not in CONCLUSIONS:
            raise AttestationValidationError(f"unsupported conclusion: {conclusion!r}")
        if statement_kind not in STATEMENT_KINDS:
            raise AttestationValidationError(f"unsupported statement kind: {statement_kind!r}")
        if decision_key:
            existing_rows = store.list_rows(
                store.TABLE_CLAIMS, where="decision_key = ?", params=(decision_key,), limit=1
            )
            if existing_rows:
                return _decode(existing_rows[0], _CLAIM_JSON), True
        if request_key:
            existing_rows = store.list_rows(
                store.TABLE_CLAIMS,
                where="case_id = ? AND request_key = ?",
                params=(case["case_id"], request_key),
                limit=1,
            )
            if existing_rows:
                existing = _decode(existing_rows[0], _CLAIM_JSON)
                if request_digest and str(existing.get("request_digest")) != request_digest:
                    raise AttestationConflictError(
                        "request_key was already used with different correction content"
                    )
                return existing, True

        old: dict[str, Any] | None = None
        if supersedes_claim_id:
            old = _load_claim(supersedes_claim_id)
            if old is None or old["case_id"] != case["case_id"]:
                raise AttestationValidationError("superseded claim does not belong to this case")
            if str(old.get("validity_status")) != CLAIM_ACTIVE:
                raise AttestationStateError("only the current active statement can be superseded")
            corrects_claim_id = corrects_claim_id or old["claim_id"]

        claim_id = str(uuid4())
        root_id = old["root_claim_id"] if old else claim_id
        version = int(old.get("version") or 1) + 1 if old else 1
        policy = dict(case.get("policy") or {})
        visibility = str((old or {}).get("visibility") or policy.get("visibility") or "CASE_PARTIES").upper()
        readers = list((old or {}).get("authorized_readers") or policy.get("authorized_readers") or [])
        disclosed_at = issued_at_iso if visibility == "PUBLIC" else None
        basis_body = dict(basis or {})
        summary = public_summary or self._default_public_summary(
            proposition_text=case["proposition_text"],
            statement_kind=statement_kind,
            conclusion=conclusion,
            observation_start=observation_start or case["observation_start"],
            observation_end=observation_end or case["observation_end"],
            version=version,
            supersedes_claim_id=supersedes_claim_id,
            investigated=investigated,
        )
        signer = signer_id or f"{case['service_id']}:officer"
        row = {
            "claim_id": claim_id,
            "case_id": case["case_id"],
            "root_claim_id": root_id,
            "issuer_id": normalize_identity(issuer_id) if issuer_id else case["service_id"],
            "signer_id": normalize_identity(signer),
            "statement_kind": statement_kind,
            "conclusion": conclusion,
            "version": version,
            "supersedes_claim_id": supersedes_claim_id,
            "corrects_claim_id": corrects_claim_id,
            "period_index": int(period_index) if period_index is not None else None,
            "observation_start": observation_start or case["observation_start"],
            "observation_end": observation_end or case["observation_end"],
            "proposition_id": case["proposition_id"],
            "proposition_text": case["proposition_text"],
            "protocol_version": case["protocol_version"],
            "issued_at": issued_at_iso,
            "effective_from": issued_at_iso,
            "disclosed_at": disclosed_at,
            "valid_until": valid_until,
            "validity_status": CLAIM_ACTIVE,
            "superseded_at": None,
            "superseded_by_claim_id": None,
            "withdrawn_at": None,
            "visibility": visibility,
            "authorized_readers_json": readers,
            "investigated": 1 if investigated else 0,
            "challengeable_until": challengeable_until,
            "basis_json": basis_body,
            "evidence_refs_json": list(evidence_refs or []),
            "public_summary": summary,
            "decision_id": decision_id,
            "decision_key": decision_key,
            "request_key": request_key,
            "request_digest": request_digest,
            "created_at": issued_at_iso,
        }
        store.insert_row(store.TABLE_CLAIMS, row)
        if old is not None:
            store.update_row(
                store.TABLE_CLAIMS,
                "claim_id",
                old["claim_id"],
                {
                    "validity_status": CLAIM_SUPERSEDED,
                    "superseded_at": issued_at_iso,
                    "superseded_by_claim_id": claim_id,
                },
            )
        updates: dict[str, Any] = {}
        if old is None:
            if not case.get("issued_at"):
                updates["issued_at"] = issued_at_iso
            if statement_kind == KIND_PERIOD_REPORT:
                updates["periods_reported"] = int(case.get("periods_reported") or 0) + 1
            elif statement_kind == KIND_MISSING_REPORT:
                updates["periods_missing"] = int(case.get("periods_missing") or 0) + 1
            status = str(case.get("status"))
            if status in {CASE_OPEN, CASE_UNDER_REVIEW, CASE_AWAITING_MATERIAL, CASE_AWAITING_SERVICE}:
                updates["status"] = CASE_ISSUED
                updates["status_reason"] = None
            if updates:
                store.update_row(store.TABLE_CASES, "case_id", case["case_id"], updates)
            if statement_kind != KIND_MISSING_REPORT and conclusion not in {
                CONCLUSION_INCOMPLETE,
                CONCLUSION_NO_REPORT,
            }:
                refreshed = _load_case(case["case_id"])
                if refreshed is not None:
                    self._release_fee(refreshed, now_iso=issued_at_iso, actor_id=case["service_id"])
        self._emit(
            "attestation.claim_corrected" if old is not None else "attestation.claim_issued",
            actor_id=signer,
            payload={
                "claim_id": claim_id,
                "case_id": case["case_id"],
                "root_claim_id": root_id,
                "statement_kind": statement_kind,
                "conclusion": conclusion,
                "version": version,
                "supersedes_claim_id": supersedes_claim_id,
                "period_index": row["period_index"],
                "observation_start": row["observation_start"],
                "observation_end": row["observation_end"],
                "issued_at": issued_at_iso,
                "investigated": bool(investigated),
                "visibility": visibility,
                "evidence_refs": list(evidence_refs or []),
                "basis": basis_body,
            },
            now=issued_dt,
        )
        return _load_claim(claim_id), False

    @staticmethod
    def _default_public_summary(
        *,
        proposition_text: str,
        statement_kind: str,
        conclusion: str,
        observation_start: str,
        observation_end: str,
        version: int,
        supersedes_claim_id: str | None,
        investigated: bool,
    ) -> str:
        window = f"[{observation_start}, {observation_end})"
        if conclusion == CONCLUSION_DEFAULT_PASS:
            return (
                f"No valid challenge was filed by the deadline for '{proposition_text}' over {window}. "
                "This is a procedural no-objection pass (DEFAULT_PASS); it is not an investigation finding."
            )
        if conclusion == CONCLUSION_NO_REPORT:
            return (
                f"No report was delivered for the relevant period of '{proposition_text}' over {window}. "
                "This entry records the missing report only; it is not a finding about the subject."
            )
        if conclusion == CONCLUSION_INCOMPLETE:
            return (
                f"The review of '{proposition_text}' over {window} did not reach a substantive determination. "
                "This is a procedural INCOMPLETE record, not a finding."
            )
        prefix = "Correction: " if statement_kind == KIND_CORRECTION or version > 1 else ""
        text = f"{prefix}Statement for '{proposition_text}' over {window}: {conclusion}."
        if not investigated:
            text += " No investigation was conducted."
        if supersedes_claim_id:
            text += f" Supersedes claim {supersedes_claim_id} (version {version})."
        return text

    def correct_statement(
        self,
        *,
        case_id: str,
        actor_id: str,
        new_conclusion: str,
        reason: str,
        claim_id: str | None = None,
        basis: Mapping[str, Any] | None = None,
        evidence_refs: Sequence[str] | None = None,
        public_summary: str | None = None,
        request_key: str | None = None,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Append a correction version on a substantiated ground (no deletion, no rollback).

        Only the issuing service operator may correct.  The old claim keeps its
        row, issue time, observation window and visibility; ``as_of`` views
        before the correction still see the old version as ``ACTIVE``.  No
        ledger entry is reversed; new compensation must be a separate real
        payment/contract.  The case's closed/issued status is not rewritten.
        """
        store.ensure_schema()
        now_dt = _now(now)
        now_iso = _iso(now_dt)
        conclusion = str(new_conclusion or "").strip().upper()
        if conclusion not in {
            CONCLUSION_FOUND,
            CONCLUSION_NOT_FOUND,
            CONCLUSION_INCONCLUSIVE,
            CONCLUSION_INSUFFICIENT,
            CONCLUSION_INCOMPLETE,
        }:
            raise AttestationValidationError(
                "correction conclusion must be FOUND, NOT_FOUND, INCONCLUSIVE, "
                "INSUFFICIENT_MATERIAL or INCOMPLETE"
            )
        reason_text = str(reason or "").strip()
        if not reason_text:
            raise AttestationValidationError("correction reason is required")
        evidence = list(evidence_refs or [])
        requested_claim_id = claim_id
        digest = _digest(
            {
                "new_conclusion": conclusion,
                "reason": reason_text,
                "requested_claim_id": requested_claim_id,
                "basis": dict(basis or {}),
                "evidence_refs": evidence,
            }
        )
        with _atomic_write():
            case = _load_case(case_id)
            if case is None:
                _deny()
            service = _load_service(case["service_id"])
            if service is None or not self._service_operator(actor_id, service):
                _deny()
            if request_key:
                existing_rows = store.list_rows(
                    store.TABLE_CLAIMS,
                    where="case_id = ? AND request_key = ?",
                    params=(case_id, request_key),
                    limit=1,
                )
                if existing_rows:
                    existing = _decode(existing_rows[0], _CLAIM_JSON)
                    if str(existing.get("request_digest")) != digest:
                        raise AttestationConflictError(
                            "request_key was already used with different correction content"
                        )
                    return {
                        "claim_id": existing["claim_id"],
                        "version": int(existing.get("version") or 1),
                        "supersedes_claim_id": existing.get("supersedes_claim_id"),
                        "claim": case_claim_view(existing, now_iso),
                        "idempotent": True,
                    }
            status = str(case.get("status"))
            if status not in {CASE_ISSUED, CASE_CLOSED}:
                raise AttestationStateError(
                    f"case in status {status} cannot be corrected (only ISSUED/CLOSED)"
                )
            claims = self._claim_rows_for_case(case_id)
            if claim_id:
                target = next((c for c in claims if c["claim_id"] == claim_id), None)
                if target is None:
                    _deny()
            else:
                active = [c for c in claims if str(c.get("validity_status")) == CLAIM_ACTIVE]
                if not active:
                    raise AttestationStateError("case has no active statement to correct")
                target = sorted(active, key=lambda c: (_parse_dt(c["issued_at"]), int(c.get("version") or 1)))[-1]
            if str(target.get("validity_status")) != CLAIM_ACTIVE:
                raise AttestationStateError("only the current active statement can be corrected")
            for mid in evidence:
                material = _load_material(mid)
                if material is None or material["case_id"] != case_id:
                    raise AttestationValidationError(f"evidence_ref {mid!r} is not a material of this case")
            basis_body = dict(basis or {})
            basis_body.setdefault("basis", "correction")
            basis_body["correction_reason"] = reason_text
            basis_body["corrects_claim_id"] = target["claim_id"]
            new_claim, idempotent = self._create_claim(
                case,
                decision_key=None,
                statement_kind=KIND_CORRECTION,
                conclusion=conclusion,
                issued_at_iso=now_iso,
                issued_dt=now_dt,
                investigated=True,
                period_index=target.get("period_index"),
                observation_start=target["observation_start"],
                observation_end=target["observation_end"],
                basis=basis_body,
                evidence_refs=evidence,
                public_summary=public_summary or "",
                signer_id=f"{case['service_id']}:officer",
                request_key=request_key,
                request_digest=digest,
                supersedes_claim_id=target["claim_id"],
                corrects_claim_id=target["claim_id"],
            )
        return {
            "claim_id": new_claim["claim_id"],
            "version": int(new_claim.get("version") or 1),
            "supersedes_claim_id": new_claim.get("supersedes_claim_id"),
            "claim": case_claim_view(new_claim, now_iso),
            "idempotent": idempotent,
        }

    def withdraw_statement(
        self,
        *,
        claim_id: str,
        actor_id: str,
        reason: str,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Withdraw the current active statement without deleting it.

        Old views (``as_of`` before withdrawal) still see ``ACTIVE``; the row
        is retained.  No money is reversed.
        """
        store.ensure_schema()
        now_dt = _now(now)
        now_iso = _iso(now_dt)
        claim = _load_claim(claim_id)
        if claim is None:
            _deny()
        case = _load_case(claim["case_id"])
        if case is None:
            _deny()
        service = _load_service(case["service_id"])
        if service is None or not self._service_operator(actor_id, service):
            _deny()
        if str(claim.get("validity_status")) == CLAIM_WITHDRAWN:
            return {
                "claim_id": claim_id,
                "validity_status": CLAIM_WITHDRAWN,
                "claim": case_claim_view(claim, now_iso),
                "idempotent": True,
            }
        if str(claim.get("validity_status")) != CLAIM_ACTIVE:
            raise AttestationStateError("only the current active statement can be withdrawn")
        with _atomic_write():
            store.update_row(
                store.TABLE_CLAIMS,
                "claim_id",
                claim_id,
                {"validity_status": CLAIM_WITHDRAWN, "withdrawn_at": now_iso},
            )
            self._emit(
                "attestation.claim_withdrawn",
                actor_id=actor_id,
                payload={"claim_id": claim_id, "case_id": case["case_id"], "reason": str(reason or "")},
                now=now_dt,
            )
        updated = _load_claim(claim_id)
        return {
            "claim_id": claim_id,
            "validity_status": CLAIM_WITHDRAWN,
            "claim": case_claim_view(updated, now_iso),
            "idempotent": False,
        }

    def disclose_statement(
        self,
        *,
        claim_id: str,
        actor_id: str,
        public_summary: str | None = None,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Explicitly disclose a current statement publicly (public projection only).

        Authorised by the client (or a listed disclosure authoriser, or the
        service operator when the accepted terms allow public disclosure).  The
        public projection contains the conclusion, proposition, window, issue
        time and public-safe basis; working-paper ids/content are never
        included.  Before ``disclosed_at`` a public observer cannot read it.
        """
        store.ensure_schema()
        now_dt = _now(now)
        now_iso = _iso(now_dt)
        claim = _load_claim(claim_id)
        if claim is None:
            _deny()
        case = _load_case(claim["case_id"])
        if case is None:
            _deny()
        service = _load_service(case["service_id"])
        policy = case.get("policy") if isinstance(case.get("policy"), Mapping) else {}
        authorizers = list(policy.get("disclosure_authorizers") or [])
        if same_identity(actor_id, case.get("client_id")):
            allowed = True
        elif _identity_in(actor_id, authorizers):
            allowed = True
        elif service is not None and self._service_operator(actor_id, service) and policy.get("public_disclosure_allowed"):
            allowed = True
        else:
            allowed = False
        if not allowed:
            _deny()
        if str(claim.get("visibility")) == "PUBLIC" and claim.get("disclosed_at"):
            return {
                "claim_id": claim_id,
                "visibility": "PUBLIC",
                "disclosed_at": claim.get("disclosed_at"),
                "idempotent": True,
                "public_view": public_claim_view(claim, now_iso),
            }
        if str(claim.get("validity_status")) != CLAIM_ACTIVE:
            raise AttestationStateError("only a current active statement can be newly disclosed")
        if _parse_dt(claim.get("issued_at")) > now_dt:
            raise AttestationStateError("a statement cannot be disclosed before it is issued")
        summary = str(public_summary or "").strip() or claim.get("public_summary") or ""
        with _atomic_write():
            store.update_row(
                store.TABLE_CLAIMS,
                "claim_id",
                claim_id,
                {"visibility": "PUBLIC", "disclosed_at": now_iso, "public_summary": summary},
            )
            self._emit(
                "attestation.claim_disclosed",
                actor_id=actor_id,
                payload={"claim_id": claim_id, "case_id": case["case_id"], "disclosed_at": now_iso, "scope": "PUBLIC"},
                now=now_dt,
            )
        updated = _load_claim(claim_id)
        return {
            "claim_id": claim_id,
            "visibility": "PUBLIC",
            "disclosed_at": now_iso,
            "idempotent": False,
            "public_view": public_claim_view(updated, now_iso),
        }

    def get_claim(
        self,
        observer_id: str | None = None,
        claim_id: str | None = None,
        *,
        as_of: object | None = None,
        contract_id: str | None = None,
    ) -> dict[str, Any]:
        """Read one statement at an ``as_of`` view.

        ``observer_id=None`` is the trusted internal path.  Any other observer
        gets the case-reader view (with working-paper refs) or the restricted
        public/contract view.  Before ``issued_at`` the statement is not
        readable; unauthorised and missing ids raise the same generic error.
        """
        store.ensure_schema(readonly=True)
        claim = _load_claim(claim_id)
        if claim is None:
            _deny()
        when = _now(as_of) if as_of is not None else _now()
        if _parse_dt(claim.get("issued_at"), name="issued_at") > when:
            _deny()
        case = _load_case(claim["case_id"])
        if case is None:
            _deny()
        service = _load_service(case["service_id"])
        reviewer = _load_service(case.get("reviewer_service_id")) if case.get("reviewer_service_id") else None
        as_of_iso = _iso(when)
        if not claim_readable_by(
            observer_id,
            claim,
            case=case,
            service=service,
            reviewer=reviewer,
            as_of=when,
            contract_id=contract_id,
        ):
            _deny()
        is_case_reader = observer_id is None or _case_is_readable(observer_id, case, service=service, reviewer=reviewer)
        if is_case_reader:
            return case_claim_view(claim, as_of_iso)
        return public_claim_view(claim, as_of_iso)

    def list_claims(
        self,
        observer_id: str | None = None,
        case_id: str | None = None,
        *,
        as_of: object | None = None,
        include_superseded: bool = True,
    ) -> list[dict[str, Any]]:
        """List statements for a case visible to a case reader as of a time."""
        store.ensure_schema(readonly=True)
        case = _load_case(case_id)
        if case is None:
            _deny()
        service = _load_service(case["service_id"])
        reviewer = _load_service(case.get("reviewer_service_id")) if case.get("reviewer_service_id") else None
        if not _case_is_readable(observer_id, case, service=service, reviewer=reviewer):
            _deny()
        when = _now(as_of) if as_of is not None else _now()
        as_of_iso = _iso(when)
        out: list[dict[str, Any]] = []
        for claim in self._claim_rows_for_case(case_id, as_of_dt=when):
            status = claim_as_of_status(claim, when)
            if not include_superseded and status != CLAIM_ACTIVE:
                continue
            out.append(case_claim_view(claim, as_of_iso))
        return out
