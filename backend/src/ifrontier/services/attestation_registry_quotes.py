"""Attestation order requests, offers, counters and quote reads."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Mapping
from uuid import uuid4

from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.services.account_authority import normalize_identity
from ifrontier.infra.sqlite import attestations as store
from ifrontier.services.attestation_registry_common import (
    AttestationConflictError,
    AttestationStateError,
    AttestationValidationError,
    BondCapacityError,
    PaymentError,
    QUOTE_OFFERED,
    QUOTE_REJECTED,
    QUOTE_REQUESTED,
    QUOTE_WITHDRAWN,
    SERVICE_ACTIVE,
    ServiceUnavailableError,
    _QUOTE_JSON,
    _atomic_write,
    _decode,
    _deep_merge,
    _deny,
    _int_value,
    _iso,
    _json_mapping,
    _load_quote,
    _load_service,
    _now,
    same_identity,
)
from ifrontier.services.attestation_registry_terms import (
    _normalize_terms,
    _validate_case_terms_against_service,
)


class _QuoteRegistryMixin:
    """Client orders and service offers before a case is opened."""

    def _quote_view(self, quote: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "quote_id": quote["quote_id"],
            "service_id": quote["service_id"],
            "client_id": quote["client_id"],
            "status": quote["status"],
            "mode": quote["mode"],
            "subject_id": quote["subject_id"],
            "object_ref": quote["object_ref"],
            "proposition_id": quote["proposition_id"],
            "proposition_text": quote["proposition_text"],
            "proposition_definition": quote.get("proposition_definition") or {},
            "observation_start": quote["observation_start"],
            "observation_end": quote["observation_end"],
            "protocol_version": quote["protocol_version"],
            "terms": dict(quote.get("terms") or {}),
            "policy": dict(quote.get("policy") or {}),
            "adapter_policy": dict(quote.get("adapter_policy") or {}),
            "pricing": dict(quote.get("pricing") or {}),
            "request_key": quote["request_key"],
            "created_at": quote["created_at"],
            "updated_at": quote["updated_at"],
            "responded_at": quote.get("responded_at"),
            "responded_by": quote.get("responded_by"),
            "response_note": quote.get("response_note"),
            "expires_at": quote.get("expires_at"),
            "accepted_at": quote.get("accepted_at"),
            "case_id": quote.get("case_id"),
            "status_reason": quote.get("status_reason"),
        }

    def request_quote(
        self,
        *,
        actor_id: str,
        service_id: str,
        request: Mapping[str, Any],
        request_key: str,
        client_id: str | None = None,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Create a client order request (``REQUESTED``); idempotent by key.

        The client asks a service for a price/offer.  The service operator then
        accepts (``OFFERED``), rejects or counters; the client accepts the
        offer to open a case.  No money moves and no adapter is called here.
        """
        store.ensure_schema()
        now_dt = _now(now)
        now_iso = _iso(now_dt)
        actor = normalize_identity(actor_id)
        client = normalize_identity(client_id) if client_id else actor
        if not actor or not same_identity(actor, client):
            _deny()
        rkey = str(request_key or "").strip()
        if not rkey:
            raise AttestationValidationError("request_key is required")
        service = _load_service(service_id)
        if service is None:
            _deny()
        if str(service.get("status")) != SERVICE_ACTIVE:
            raise ServiceUnavailableError("service is not accepting new orders")
        normalized = _normalize_terms(request, service=service, client_id=client)
        terms = normalized["terms"]
        policy = normalized["policy"]
        adapter_policy = normalized["adapter_policy"]
        if terms["fee"] > 0:
            try:
                get_snapshot(terms["fee_payer"])
            except ValueError as exc:
                raise PaymentError("fee payer account does not exist") from exc
        digest = normalized["request_digest"]
        with _atomic_write():
            existing_rows = store.list_rows(
                store.TABLE_QUOTES,
                where="service_id = ? AND client_id = ? AND request_key = ?",
                params=(service["service_id"], client, rkey),
                limit=1,
            )
            if existing_rows:
                existing = _decode(existing_rows[0], _QUOTE_JSON)
                if str(existing.get("request_digest")) != digest:
                    raise AttestationConflictError(
                        "request_key was already used with different order terms"
                    )
                return {
                    "quote_id": existing["quote_id"],
                    "status": existing["status"],
                    "quote": self._quote_view(existing),
                    "idempotent": True,
                }
            quote_id = str(uuid4())
            row = {
                "quote_id": quote_id,
                "service_id": service["service_id"],
                "client_id": client,
                "request_key": rkey,
                "request_digest": digest,
                "status": QUOTE_REQUESTED,
                "mode": terms["mode"],
                "subject_id": terms["subject_id"],
                "object_ref": terms["object_ref"],
                "proposition_id": terms["proposition_id"],
                "proposition_text": terms["proposition_text"],
                "proposition_definition_json": terms["proposition_definition"],
                "observation_start": terms["observation_start"],
                "observation_end": terms["observation_end"],
                "protocol_version": terms["protocol_version"],
                "terms_json": terms,
                "policy_json": policy,
                "adapter_policy_json": adapter_policy,
                "pricing_json": {
                    "service_pricing": dict(service.get("pricing") or {}),
                    "fee": terms["fee"],
                    "guarantee_limit": terms["guarantee_limit"],
                    "challenge_deposit": terms["challenge_deposit"],
                },
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            store.insert_row(store.TABLE_QUOTES, row)
            self._emit(
                "attestation.quote_requested",
                actor_id=client,
                payload={
                    "quote_id": quote_id,
                    "service_id": service["service_id"],
                    "client_id": client,
                    "mode": terms["mode"],
                    "object_ref": terms["object_ref"],
                },
                now=now_dt,
            )
            quote = _load_quote(quote_id)
        return {"quote_id": quote_id, "status": QUOTE_REQUESTED, "quote": self._quote_view(quote), "idempotent": False}

    def _apply_counter_terms(
        self,
        quote: Mapping[str, Any],
        counter_terms: Mapping[str, Any],
        *,
        service: Mapping[str, Any],
    ) -> dict[str, Any]:
        base = {
            "mode": quote["mode"],
            "subject_id": quote["subject_id"],
            "object_ref": quote["object_ref"],
            "proposition_id": quote["proposition_id"],
            "proposition_text": quote["proposition_text"],
            "proposition_definition": dict(quote.get("proposition_definition") or {}),
            "observation_start": quote["observation_start"],
            "observation_end": quote["observation_end"],
            "protocol_version": quote["protocol_version"],
            "fee": (quote.get("terms") or {}).get("fee"),
            "fee_payer": (quote.get("terms") or {}).get("fee_payer"),
            "guarantee_limit": (quote.get("terms") or {}).get("guarantee_limit"),
            "challenge_deposit": (quote.get("policy") or {}).get("challenge", {}).get("deposit_requested"),
            "visibility": (quote.get("policy") or {}).get("visibility"),
            "authorized_readers": (quote.get("policy") or {}).get("authorized_readers"),
            "disclosure_authorizers": (quote.get("policy") or {}).get("disclosure_authorizers"),
            "public_disclosure_allowed": (quote.get("policy") or {}).get("public_disclosure_allowed"),
            "allowed_material_submitters": (quote.get("policy") or {}).get("allowed_material_submitters"),
            "allow_degrade_guarantee": (quote.get("policy") or {}).get("allow_degrade_guarantee"),
            "material_request_limit": (quote.get("policy") or {}).get("material_request_limit"),
            "material_wait_seconds": (quote.get("policy") or {}).get("material_wait_seconds"),
            "challenge_window_seconds": (quote.get("policy") or {}).get("challenge", {}).get("window_seconds"),
            "report_interval_seconds": (quote.get("terms") or {}).get("report_interval_seconds"),
            "report_grace_seconds": (quote.get("terms") or {}).get("report_grace_seconds"),
            "report_miss_after_seconds": (quote.get("terms") or {}).get("report_miss_after_seconds"),
            "responsibility_period_seconds": (quote.get("terms") or {}).get("responsibility_period_seconds"),
            "challenge_policy": dict((quote.get("policy") or {}).get("challenge") or {}),
            "review_policy": dict((quote.get("policy") or {}).get("review") or {}),
            "adapter_policy": dict(quote.get("adapter_policy") or {}),
            "metadata": dict((quote.get("terms") or {}).get("metadata") or {}),
        }
        fixed = {
            "mode",
            "subject_id",
            "object_ref",
            "proposition_id",
            "proposition_text",
            "proposition_definition",
            "observation_start",
            "observation_end",
            "protocol_version",
        }
        allowed_keys = set(base) - fixed
        patch = _json_mapping(counter_terms, name="counter_terms")
        forbidden = set(patch) - allowed_keys
        if forbidden:
            raise AttestationValidationError(
                "counter_terms may not change fixed order fields: " + ", ".join(sorted(forbidden))
            )
        merged = dict(base)
        for key, value in patch.items():
            if key in {"challenge_policy", "review_policy", "adapter_policy"} and isinstance(value, Mapping):
                merged[key] = _deep_merge(merged.get(key) or {}, value)
            else:
                merged[key] = value
        return _normalize_terms(merged, service=service, client_id=quote["client_id"])

    def respond_to_request(
        self,
        *,
        quote_id: str,
        actor_id: str,
        decision: str,
        note: str = "",
        counter_terms: Mapping[str, Any] | None = None,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Service operator accepts, rejects or counters a client request.

        ``ACCEPT`` -> ``OFFERED`` (with bond-capacity check / optional degrade);
        ``REJECT`` -> ``REJECTED``; ``COUNTER`` -> updated terms then ``OFFERED``.
        Idempotent for replays of the same decision.
        """
        store.ensure_schema()
        now_dt = _now(now)
        now_iso = _iso(now_dt)
        quote = _load_quote(quote_id)
        if quote is None:
            _deny()
        service = _load_service(quote["service_id"])
        if service is None or not self._service_operator(actor_id, service):
            _deny()
        action = str(decision or "").strip().upper()
        if action not in {"ACCEPT", "REJECT", "COUNTER"}:
            raise AttestationValidationError("decision must be ACCEPT, REJECT or COUNTER")

        with _atomic_write():
            quote = _load_quote(quote_id)
            current = str(quote["status"])
            if current == QUOTE_OFFERED and action == "ACCEPT":
                return {"quote_id": quote_id, "status": current, "quote": self._quote_view(quote), "idempotent": True, "degraded": False}
            if current == QUOTE_REJECTED and action == "REJECT":
                return {"quote_id": quote_id, "status": current, "quote": self._quote_view(quote), "idempotent": True, "degraded": False}
            if current != QUOTE_REQUESTED:
                raise AttestationStateError(f"quote in status {current} cannot be answered with {action}")
            if str(service.get("status")) != SERVICE_ACTIVE:
                raise ServiceUnavailableError("service is not accepting orders")

            if action == "REJECT":
                store.update_row(
                    store.TABLE_QUOTES,
                    "quote_id",
                    quote_id,
                    {
                        "status": QUOTE_REJECTED,
                        "status_reason": note or "rejected by service",
                        "responded_at": now_iso,
                        "responded_by": normalize_identity(actor_id),
                        "response_note": note,
                        "updated_at": now_iso,
                    },
                )
                self._emit(
                    "attestation.quote_rejected",
                    actor_id=actor_id,
                    payload={"quote_id": quote_id, "service_id": service["service_id"], "note": note},
                    now=now_dt,
                )
                updated = _load_quote(quote_id)
                return {"quote_id": quote_id, "status": QUOTE_REJECTED, "quote": self._quote_view(updated), "idempotent": False, "degraded": False}

            if action == "COUNTER":
                if not counter_terms:
                    raise AttestationValidationError("counter_terms is required for COUNTER")
                normalized = self._apply_counter_terms(quote, counter_terms, service=service)
            else:
                normalized = {
                    "terms": dict(quote.get("terms") or {}),
                    "policy": dict(quote.get("policy") or {}),
                    "adapter_policy": dict(quote.get("adapter_policy") or {}),
                }
            terms = normalized["terms"]
            policy = normalized["policy"]
            adapter_policy = normalized["adapter_policy"]
            _validate_case_terms_against_service(service, terms, policy)
            degraded = False
            degraded_from = None
            bond_note = None
            guarantee = float(terms.get("guarantee_limit") or 0.0)
            if guarantee > 0:
                capacity = self._bond_capacity(service)
                available = float(capacity["available"])
                if guarantee > available + 1e-9:
                    required_liability = float(policy.get("max_service_liability") or 0.0)
                    if terms.get("allow_degrade_guarantee") and required_liability <= available + 1e-9:
                        degraded_from = guarantee
                        guarantee = round(available, 6)
                        terms["guarantee_limit"] = guarantee
                        degraded = True
                        bond_note = (
                            f"guarantee degraded from {degraded_from} to {guarantee} "
                            "because the real bond account cannot cover the requested pledge"
                        )
                    else:
                        raise BondCapacityError(
                            "service bond capacity is insufficient for the requested guarantee "
                            f"(available {available}, requested {guarantee})"
                        )
            offer_ttl = _int_value(terms.get("offer_ttl_seconds"), name="offer_ttl_seconds", default=3600)
            expires_at = _iso(now_dt + timedelta(seconds=offer_ttl))
            pricing = {
                "service_pricing": dict(service.get("pricing") or {}),
                "fee": terms.get("fee", 0.0),
                "guarantee_limit": guarantee,
                "challenge_deposit": terms.get("challenge_deposit", 0.0),
                "bond_available_at_offer": self._bond_capacity(service)["available"],
            }
            if degraded:
                pricing["degraded_from"] = degraded_from
                pricing["degrade_note"] = bond_note
            store.update_row(
                store.TABLE_QUOTES,
                "quote_id",
                quote_id,
                {
                    "status": QUOTE_OFFERED,
                    "terms_json": terms,
                    "policy_json": policy,
                    "adapter_policy_json": adapter_policy,
                    "pricing_json": pricing,
                    "responded_at": now_iso,
                    "responded_by": normalize_identity(actor_id),
                    "response_note": note,
                    "expires_at": expires_at,
                    "status_reason": bond_note,
                    "updated_at": now_iso,
                },
            )
            self._emit(
                "attestation.quote_offered" if action == "ACCEPT" else "attestation.quote_countered",
                actor_id=actor_id,
                payload={
                    "quote_id": quote_id,
                    "service_id": service["service_id"],
                    "fee": terms.get("fee", 0.0),
                    "guarantee_limit": guarantee,
                    "expires_at": expires_at,
                    "degraded": degraded,
                },
                now=now_dt,
            )
            updated = _load_quote(quote_id)
        return {"quote_id": quote_id, "status": QUOTE_OFFERED, "quote": self._quote_view(updated), "idempotent": False, "degraded": degraded}

    def reject_offer(
        self, *, quote_id: str, actor_id: str, note: str = "", now: object | None = None
    ) -> dict[str, Any]:
        """Client declines an offer (or withdraws a pending request)."""
        store.ensure_schema()
        now_dt = _now(now)
        quote = _load_quote(quote_id)
        if quote is None or not same_identity(actor_id, quote.get("client_id")):
            _deny()
        current = str(quote["status"])
        if current in {QUOTE_REJECTED, QUOTE_WITHDRAWN}:
            return {"quote_id": quote_id, "status": current, "quote": self._quote_view(quote), "idempotent": True}
        if current not in {QUOTE_REQUESTED, QUOTE_OFFERED}:
            raise AttestationStateError(f"quote in status {current} cannot be withdrawn by the client")
        with _atomic_write():
            store.update_row(
                store.TABLE_QUOTES,
                "quote_id",
                quote_id,
                {
                    "status": QUOTE_WITHDRAWN,
                    "status_reason": note or "withdrawn by client",
                    "updated_at": _iso(now_dt),
                },
            )
            self._emit(
                "attestation.quote_withdrawn",
                actor_id=actor_id,
                payload={"quote_id": quote_id, "note": note},
                now=now_dt,
            )
            updated = _load_quote(quote_id)
        return {"quote_id": quote_id, "status": QUOTE_WITHDRAWN, "quote": self._quote_view(updated), "idempotent": False}

    def get_quote(self, *, observer_id: str, quote_id: str) -> dict[str, Any]:
        """Quote is readable by its client and the service operator/controller."""
        store.ensure_schema(readonly=True)
        quote = _load_quote(quote_id)
        if quote is None:
            _deny()
        service = _load_service(quote["service_id"])
        if not (same_identity(observer_id, quote.get("client_id")) or (service and self._service_operator(observer_id, service))):
            _deny()
        return self._quote_view(quote)

    def list_quotes(self, *, observer_id: str, service_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        store.ensure_schema(readonly=True)
        actor = normalize_identity(observer_id)
        rows = store.list_rows(store.TABLE_QUOTES, order_by="created_at ASC, rowid ASC")
        out: list[dict[str, Any]] = []
        for row in rows:
            quote = _decode(row, _QUOTE_JSON)
            if service_id and quote["service_id"] != service_id:
                continue
            service = _load_service(quote["service_id"])
            if same_identity(actor, quote.get("client_id")) or (service and self._service_operator(actor, service)):
                out.append(self._quote_view(quote))
            if len(out) >= int(limit):
                break
        return out
