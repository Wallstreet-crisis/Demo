"""Attestation case queries, as-of views and quote acceptance."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence
from uuid import uuid4
import math

from ifrontier.services.account_authority import account_controller_actors, normalize_identity
from ifrontier.infra.sqlite import attestations as store
from ifrontier.services.attestation_registry_common import (
    AttestationStateError,
    AttestationValidationError,
    BondCapacityError,
    CASE_OPEN,
    MODE_NO_OBJECTION,
    MODE_PERIODIC,
    QUOTE_ACCEPTED,
    QUOTE_EXPIRED,
    QUOTE_OFFERED,
    SERVICE_ACTIVE,
    ServiceUnavailableError,
    _CASE_JSON,
    _CHALLENGE_JSON,
    _CLAIM_JSON,
    _MATERIAL_JSON,
    _atomic_write,
    _decode,
    _deny,
    _iso,
    _load_case,
    _load_quote,
    _load_service,
    _now,
    _parse_dt,
    same_identity,
)
from ifrontier.services.attestation_registry_terms import _validate_case_terms_against_service
from ifrontier.services.attestation_registry_views import (
    _case_is_readable,
    case_claim_view,
    material_readable_by,
)


class _CaseRegistryMixin:
    """Case reads/views and the quote -> case transition."""

    def get_case(self, observer_id: str | None = None, case_id: str | None = None, *, as_of: object | None = None) -> dict[str, Any]:
        """Read a case with its as-of statement and readable material metadata."""
        store.ensure_schema(readonly=True)
        case = _load_case(case_id)
        if case is None:
            _deny()
        when = _now(as_of) if as_of is not None else _now()
        # A case did not exist before it was created; an earlier as_of view
        # must not reveal the case (keeps history views from back-filling the
        # default world or later business registrations).
        if _parse_dt(case.get("created_at") or case.get("opened_at"), name="created_at") > when:
            _deny()
        service = _load_service(case["service_id"])
        reviewer = _load_service(case.get("reviewer_service_id")) if case.get("reviewer_service_id") else None
        if not _case_is_readable(observer_id, case, service=service, reviewer=reviewer):
            _deny()
        when_iso = _iso(when)
        claims = self._claim_rows_for_case(case_id, as_of_dt=when)
        material_rows = self._material_rows_for_case(case_id)
        readable_materials = []
        for material in material_rows:
            if not material_readable_by(
                observer_id, material, case, service=service, reviewer=reviewer, as_of=when
            ):
                continue
            readable_materials.append(
                {
                    "material_id": material["material_id"],
                    "root_material_id": material["root_material_id"],
                    "version": int(material.get("version") or 1),
                    "title": material["title"],
                    "submitted_by": material["submitted_by"],
                    "submitted_at": material["submitted_at"],
                    "source": material["source"],
                    "visibility": material["visibility"],
                    "status": material["status"],
                    "digest": material["digest"],
                    "origin": material.get("origin"),
                    "challenge_id": material.get("challenge_id"),
                    "replaces_material_id": material.get("replaces_material_id"),
                    "period_index": material.get("period_index"),
                }
            )
        challenges = self._challenge_rows_for_case(case_id)
        challenge_views = []
        for challenge in challenges:
            if _parse_dt(challenge["submitted_at"]) > when:
                continue
            challenge_views.append(self._challenge_view(challenge, case=case, service=service, reviewer=reviewer))
        return self._case_view(
            case,
            claims=claims,
            materials=readable_materials,
            challenges=challenge_views,
            as_of=when_iso,
        )

    def list_cases(
        self,
        observer_id: str | None = None,
        *,
        service_id: str | None = None,
        client_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List cases readable by the observer (isolation: no existence leak)."""
        store.ensure_schema(readonly=True)
        rows = store.list_rows(store.TABLE_CASES, order_by="created_at ASC, rowid ASC")
        # Service/reviewer rows are stable for the duration of this read; cache
        # them so a large case list does not re-read the same service per case.
        service_cache: dict[str, dict[str, Any] | None] = {}
        reviewer_cache: dict[str, dict[str, Any] | None] = {}
        out: list[dict[str, Any]] = []
        for row in rows:
            case = _decode(row, _CASE_JSON)
            if service_id and case["service_id"] != service_id:
                continue
            if client_id and not same_identity(case["client_id"], client_id):
                continue
            if status and str(case["status"]).upper() != str(status).upper():
                continue
            service_id = str(case["service_id"])
            if service_id not in service_cache:
                service_cache[service_id] = _load_service(service_id)
            service = service_cache[service_id]
            reviewer_id = case.get("reviewer_service_id")
            reviewer = None
            if reviewer_id:
                if reviewer_id not in reviewer_cache:
                    reviewer_cache[reviewer_id] = _load_service(reviewer_id)
                reviewer = reviewer_cache[reviewer_id]
            if not _case_is_readable(observer_id, case, service=service, reviewer=reviewer):
                continue
            out.append(self._case_summary(case))
            if len(out) >= int(limit):
                break
        return out

    def _case_summary(self, case: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "case_id": case["case_id"],
            "quote_id": case["quote_id"],
            "service_id": case["service_id"],
            "client_id": case["client_id"],
            "subject_id": case["subject_id"],
            "object_ref": case["object_ref"],
            "proposition_id": case["proposition_id"],
            "proposition_text": case["proposition_text"],
            "mode": case["mode"],
            "status": case["status"],
            "status_reason": case.get("status_reason"),
            "protocol_version": case["protocol_version"],
            "observation_start": case["observation_start"],
            "observation_end": case["observation_end"],
            "fee": float(case.get("fee") or 0.0),
            "fee_status": case.get("fee_status"),
            "guarantee_limit": float(case.get("guarantee_limit") or 0.0),
            "guarantee_reserved": float(case.get("guarantee_reserved") or 0.0),
            "challenge_deposit": float(case.get("challenge_deposit") or 0.0),
            "periods_total": int(case.get("periods_total") or 0),
            "periods_reported": int(case.get("periods_reported") or 0),
            "periods_missing": int(case.get("periods_missing") or 0),
            "created_at": case["created_at"],
            "opened_at": case["opened_at"],
            "issued_at": case.get("issued_at"),
            "closed_at": case.get("closed_at"),
        }

    def _case_view(
        self,
        case: Mapping[str, Any],
        *,
        claims: Sequence[Mapping[str, Any]],
        materials: Sequence[Mapping[str, Any]] | None = None,
        challenges: Sequence[Mapping[str, Any]] | None = None,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        view = self._case_summary(case)
        view.update(
            {
                "fee_payer": case["fee_payer"],
                "proposition_definition": dict(case.get("proposition_definition") or {}),
                "policy": dict(case.get("policy") or {}),
                "terms": dict(case.get("terms") or {}),
                "adapter_id": case["adapter_id"],
                "reviewer_service_id": case.get("reviewer_service_id"),
                "material_requests": int(case.get("material_requests") or 0),
                "material_requested_at": case.get("material_requested_at"),
                "material_wait_until": case.get("material_wait_until"),
                "triggered_at": case.get("triggered_at"),
                "trigger_reason": case.get("trigger_reason"),
                "next_report_due_at": case.get("next_report_due_at"),
                "challenge_window_seconds": int(case.get("challenge_window_seconds") or 0),
                "responsibility_period_seconds": int(case.get("responsibility_period_seconds") or 0),
                "report_grace_seconds": int(case.get("report_grace_seconds") or 0),
                "report_miss_after_seconds": int(case.get("report_miss_after_seconds") or 0),
                "challenge_deadline": case.get("challenge_deadline"),
                "close_at": case.get("close_at"),
                "escrow_account": case["escrow_account"],
                "challenged_at": case.get("challenged_at"),
                "superseded_at": case.get("superseded_at"),
                "superseded_by_case_id": case.get("superseded_by_case_id"),
                "last_tick_at": case.get("last_tick_at"),
                "metadata": dict(case.get("metadata") or {}),
                "as_of": as_of,
                "claims": [case_claim_view(c, as_of) for c in claims],
                "current_claims": self._current_claim_ids(claims, as_of),
                "materials": list(materials or []),
                "challenges": list(challenges or []),
            }
        )
        return view

    @staticmethod
    def _current_claim_ids(claims: Sequence[Mapping[str, Any]], as_of: str | None) -> dict[str, str]:
        """Map root_claim_id -> latest claim id issued as of ``as_of``."""
        when = _parse_dt(as_of) if as_of else _now()
        tips: dict[str, Mapping[str, Any]] = {}
        for claim in claims:
            issued = _parse_dt(claim.get("issued_at"), name="issued_at")
            if issued > when:
                continue
            root = claim.get("root_claim_id") or claim["claim_id"]
            current = tips.get(root)
            if current is None or (
                _parse_dt(current["issued_at"]) <= issued
                and int(claim.get("version") or 1) >= int(current.get("version") or 1)
            ):
                tips[root] = claim
        return {root: claim["claim_id"] for root, claim in tips.items()}

    def _claim_rows_for_case(self, case_id: str, *, as_of_dt: datetime | None = None) -> list[dict[str, Any]]:
        rows = store.list_rows(
            store.TABLE_CLAIMS,
            where="case_id = ?",
            params=(case_id,),
            # ``claim_id`` is a random UUID; version and insertion order keep
            # same-instant statements (e.g. two period reports) deterministic.
            order_by="issued_at ASC, version ASC, rowid ASC",
        )
        claims = [_decode(row, _CLAIM_JSON) for row in rows]
        if as_of_dt is not None:
            claims = [c for c in claims if _parse_dt(c.get("issued_at"), name="issued_at") <= as_of_dt]
        return claims

    def _material_rows_for_case(self, case_id: str) -> list[dict[str, Any]]:
        rows = store.list_rows(
            store.TABLE_MATERIALS,
            where="case_id = ?",
            params=(case_id,),
            order_by="submitted_at ASC, version ASC, rowid ASC",
        )
        return [_decode(row, _MATERIAL_JSON) for row in rows]

    def _challenge_rows_for_case(self, case_id: str) -> list[dict[str, Any]]:
        rows = store.list_rows(
            store.TABLE_CHALLENGES,
            where="case_id = ?",
            params=(case_id,),
            order_by="submitted_at ASC, rowid ASC",
        )
        return [_decode(row, _CHALLENGE_JSON) for row in rows]

    def _challenge_view(
        self,
        challenge: Mapping[str, Any],
        *,
        case: Mapping[str, Any] | None = None,
        service: Mapping[str, Any] | None = None,
        reviewer: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "challenge_id": challenge["challenge_id"],
            "case_id": challenge["case_id"],
            "claim_id": challenge.get("claim_id"),
            "challenger_id": challenge["challenger_id"],
            "grounds": challenge["grounds"],
            "status": challenge["status"],
            "review_level": int(challenge.get("review_level") or 1),
            "parent_challenge_id": challenge.get("parent_challenge_id"),
            "reviewer_id": challenge.get("reviewer_id"),
            "deposit_amount": float(challenge.get("deposit_amount") or 0.0),
            "deposit_paid": bool(challenge.get("deposit_paid")),
            "deposit_status": challenge.get("deposit_status"),
            "materials": list(challenge.get("materials") or []),
            "submitted_at": challenge["submitted_at"],
            "accepted_at": challenge.get("accepted_at"),
            "review_due_at": challenge.get("review_due_at"),
            "ruled_at": challenge.get("ruled_at"),
            "ruling": challenge.get("ruling"),
            "ruling_reason": challenge.get("ruling_reason"),
            "ruling_detail": dict(challenge.get("ruling_detail") or {}),
            "final": bool(challenge.get("final")),
            "appeal_deadline": challenge.get("appeal_deadline"),
        }

    def accept_quote(
        self,
        *,
        quote_id: str,
        actor_id: str,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Client accepts an ``OFFERED`` quote: open a case, reserve bond, escrow fee.

        All money movements are real ledger transfers from existing accounts;
        the guarantee is a reservation against the service's real bond account
        (never double-pledged beyond its balance).  Idempotent when the quote is
        already accepted.
        """
        store.ensure_schema()
        now_dt = _now(now)
        now_iso = _iso(now_dt)
        quote = _load_quote(quote_id)
        if quote is None or not same_identity(actor_id, quote.get("client_id")):
            _deny()
        if str(quote.get("status")) == QUOTE_OFFERED:
            expires_raw = quote.get("expires_at")
            if expires_raw and now_dt > _parse_dt(expires_raw, name="expires_at"):
                with _atomic_write():
                    current = _load_quote(quote_id) or quote
                    if str(current.get("status")) == QUOTE_OFFERED:
                        store.update_row(
                            store.TABLE_QUOTES,
                            "quote_id",
                            quote_id,
                            {"status": QUOTE_EXPIRED, "status_reason": "offer expired", "updated_at": now_iso},
                        )
                        self._emit(
                            "attestation.quote_expired",
                            actor_id=actor_id,
                            payload={"quote_id": quote_id},
                            now=now_dt,
                        )
                raise AttestationStateError("quote offer expired; request a new quote")
        with _atomic_write():
            quote = _load_quote(quote_id)
            if str(quote["status"]) == QUOTE_ACCEPTED:
                case = _load_case(quote.get("case_id"))
                return {
                    "case_id": case["case_id"] if case else quote.get("case_id"),
                    "quote_id": quote_id,
                    "status": CASE_OPEN if case else QUOTE_ACCEPTED,
                    "case": self._case_view(case, claims=self._claim_rows_for_case(case["case_id"])) if case else None,
                    "idempotent": True,
                }
            if str(quote["status"]) != QUOTE_OFFERED:
                raise AttestationStateError(
                    f"quote in status {quote['status']} cannot be accepted (service must offer first)"
                )
            service = _load_service(quote["service_id"])
            if service is None:
                _deny()
            if str(service.get("status")) != SERVICE_ACTIVE:
                raise ServiceUnavailableError("service is not accepting new orders")
            terms = dict(quote.get("terms") or {})
            policy = dict(quote.get("policy") or {})
            adapter_policy = dict(quote.get("adapter_policy") or {})
            _validate_case_terms_against_service(service, terms, policy)
            obs_start = _parse_dt(terms["observation_start"], name="observation_start")
            obs_end = _parse_dt(terms["observation_end"], name="observation_end")
            if obs_end <= now_dt:
                raise AttestationValidationError(
                    "the observation window has already ended; a new quote is required"
                )
            fee = float(terms.get("fee") or 0.0)
            fee_payer = normalize_identity(terms.get("fee_payer") or quote["client_id"])
            if fee > 0 and not any(same_identity(quote["client_id"], c) for c in account_controller_actors(fee_payer)):
                raise AttestationValidationError("fee_payer must be controlled by the client")

            guarantee = float(terms.get("guarantee_limit") or 0.0)
            if guarantee > 0:
                capacity = self._bond_capacity(service)
                available = float(capacity["available"])
                if guarantee > available + 1e-9:
                    required_liability = float(policy.get("max_service_liability") or 0.0)
                    if terms.get("allow_degrade_guarantee") and required_liability <= available + 1e-9:
                        terms["guarantee_limit"] = round(available, 6)
                        guarantee = terms["guarantee_limit"]
                    else:
                        raise BondCapacityError(
                            "service bond capacity is no longer sufficient for the offered guarantee "
                            f"(available {available}, offered {guarantee})"
                        )

            case_id = str(uuid4())
            escrow = f"attestation:case:{case_id}:escrow"
            self._ensure_account(escrow, "escrow")
            self._ensure_account(service["operating_account"], "service")
            self._ensure_account(service["bond_account"], "service")

            report = dict(policy.get("report") or {})
            interval = report.get("interval_seconds")
            periods_total = 0
            next_due = None
            if str(terms["mode"]) == MODE_PERIODIC and interval:
                duration = (obs_end - obs_start).total_seconds()
                periods_total = max(1, int(math.ceil(duration / float(interval))))
                first_end = min(obs_start + timedelta(seconds=float(interval)), obs_end)
                next_due = _iso(first_end)
            window = int((policy.get("challenge") or {}).get("window_seconds") or 0)
            grace = int(report.get("grace_seconds") or 0)
            miss_after = int(report.get("miss_after_seconds") or 0)
            responsibility = int(report.get("responsibility_period_seconds") or 0)
            challenge_deadline = (
                _iso(obs_end + timedelta(seconds=window))
                if str(terms["mode"]) == MODE_NO_OBJECTION
                else None
            )
            close_at = _iso(obs_end + timedelta(seconds=window + responsibility + grace + miss_after))
            review = dict(policy.get("review") or {})
            reviewer_service_id = (
                review.get("reviewer_service_id")
                if str(review.get("mode", "")).upper() != "SELF_FINAL"
                else None
            )
            fee_status = "ESCROWED" if fee > 0 else "NONE"
            case_row = {
                "case_id": case_id,
                "quote_id": quote_id,
                "service_id": service["service_id"],
                "client_id": quote["client_id"],
                "fee_payer": fee_payer,
                "subject_id": terms["subject_id"],
                "object_ref": terms["object_ref"],
                "proposition_id": terms["proposition_id"],
                "proposition_text": terms["proposition_text"],
                "proposition_definition_json": terms["proposition_definition"],
                "observation_start": terms["observation_start"],
                "observation_end": terms["observation_end"],
                "protocol_version": terms["protocol_version"],
                "mode": terms["mode"],
                "status": CASE_OPEN,
                "status_reason": None,
                "terms_json": terms,
                "policy_json": policy,
                "adapter_policy_json": adapter_policy,
                "adapter_id": str(service.get("adapter_id") or "offline:deterministic"),
                "reviewer_service_id": normalize_identity(reviewer_service_id) if reviewer_service_id else None,
                "fee": fee,
                "fee_status": fee_status,
                "guarantee_limit": guarantee,
                "guarantee_reserved": 0.0,
                "challenge_deposit": float((policy.get("challenge") or {}).get("deposit") or 0.0),
                "request_key": quote["request_key"],
                "report_interval_seconds": interval,
                "periods_total": periods_total,
                "periods_reported": 0,
                "periods_missing": 0,
                "material_requests": 0,
                "material_requested_at": None,
                "material_wait_until": None,
                "triggered_at": None,
                "trigger_reason": None,
                "next_report_due_at": next_due,
                "challenge_window_seconds": window,
                "responsibility_period_seconds": responsibility,
                "report_grace_seconds": grace,
                "report_miss_after_seconds": miss_after,
                "challenge_deadline": challenge_deadline,
                "close_at": close_at,
                "escrow_account": escrow,
                "created_at": now_iso,
                "opened_at": now_iso,
                "issued_at": None,
                "challenged_at": None,
                "closed_at": None,
                "superseded_at": None,
                "superseded_by_case_id": None,
                "last_tick_at": None,
                "metadata_json": dict(terms.get("metadata") or {}),
            }
            store.insert_row(store.TABLE_CASES, case_row)
            store.update_row(
                store.TABLE_QUOTES,
                "quote_id",
                quote_id,
                {
                    "status": QUOTE_ACCEPTED,
                    "accepted_at": now_iso,
                    "case_id": case_id,
                    "terms_json": terms,
                    "policy_json": policy,
                    "updated_at": now_iso,
                },
            )
            reservation = self._reserve_bond(
                service,
                ref_kind="CASE",
                ref_id=case_id,
                amount=guarantee,
                now_iso=now_iso,
                note="result-liability guarantee reservation",
            )
            if reservation is not None:
                store.update_row(store.TABLE_CASES, "case_id", case_id, {"guarantee_reserved": guarantee})
            if fee > 0:
                self._apply_payment(
                    payment_key=f"case:{case_id}:fee_escrow",
                    from_account=fee_payer,
                    to_account=escrow,
                    amount=fee,
                    kind="FEE_ESCROW",
                    case_id=case_id,
                    now_iso=now_iso,
                    actor_id=quote["client_id"],
                    note="case fee held in escrow until a statement is issued",
                )
            self._emit(
                "attestation.case_opened",
                actor_id=quote["client_id"],
                payload={
                    "case_id": case_id,
                    "quote_id": quote_id,
                    "service_id": service["service_id"],
                    "client_id": quote["client_id"],
                    "subject_id": terms["subject_id"],
                    "mode": terms["mode"],
                    "object_ref": terms["object_ref"],
                    "observation_start": terms["observation_start"],
                    "observation_end": terms["observation_end"],
                    "fee": fee,
                    "fee_payer": fee_payer,
                    "guarantee_limit": guarantee,
                    "challenge_deadline": challenge_deadline,
                    "close_at": close_at,
                },
                now=now_dt,
            )
            if reservation is not None:
                self._emit(
                    "attestation.bond_reserved",
                    actor_id=service["service_id"],
                    payload={
                        "case_id": case_id,
                        "service_id": service["service_id"],
                        "bond_account": service["bond_account"],
                        "amount": guarantee,
                    },
                    now=now_dt,
                )
            case = _load_case(case_id)
        return {
            "case_id": case_id,
            "quote_id": quote_id,
            "status": CASE_OPEN,
            "case": self._case_view(case, claims=[]),
            "idempotent": False,
        }
