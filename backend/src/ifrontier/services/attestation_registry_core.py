"""Attestation service identity lifecycle (registration, pricing, exit, reactivation)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence
from uuid import uuid4

from ifrontier.infra.sqlite.db import get_connection
from ifrontier.infra.sqlite.ledger import get_snapshot
from ifrontier.services.account_authority import normalize_account, normalize_identity
from ifrontier.infra.sqlite import attestations as store
from ifrontier.services.attestation_registry_common import (
    AttestationConflictError,
    AttestationStateError,
    AttestationValidationError,
    DEFAULT_PROTOCOL_VERSION,
    DEFAULT_REVIEWER_ID,
    DEFAULT_SERVICE_ID,
    MODES,
    MODE_EXCEPTION,
    MODE_NO_OBJECTION,
    MODE_PERIODIC,
    SERVICE_ACTIVE,
    SERVICE_EXITING,
    SERVICE_KIND_DEFAULT_NPC,
    SERVICE_KIND_DEFAULT_REVIEWER,
    SERVICE_KIND_PLAYER,
    SERVICE_TERMINATED,
    _SERVICE_JSON,
    _atomic_write,
    _decode,
    _deny,
    _float_value,
    _iso,
    _json_mapping,
    _load_service,
    _normalize_identity,
    _now,
    _str_list,
    same_identity,
)


class _ServiceRegistryMixin:
    """Service identity lifecycle and shared state helpers."""

    def _emit(
        self,
        event_type: str,
        *,
        actor_id: object | None,
        payload: Mapping[str, Any],
        now: datetime,
    ) -> None:
        from ifrontier.domain.events.envelope import EventEnvelopeJson

        actor = None
        if actor_id:
            actor = {"user_id": str(actor_id)}
        env = EventEnvelopeJson(
            event_id=uuid4(),
            event_type=str(event_type),
            occurred_at=now,
            actor=actor,
            payload=dict(payload),
        )
        self._event_store.append(env)

    @staticmethod
    def _ensure_account(account_id: object, owner_type: str = "user") -> str:
        aid = normalize_account(account_id)
        if not aid:
            raise AttestationValidationError("account id is required")
        get_connection().execute(
            "INSERT OR IGNORE INTO accounts(account_id, owner_type, cash) VALUES (?, ?, 0)",
            (aid, owner_type),
        )
        return aid

    @staticmethod
    def _account_cash(account_id: object) -> float:
        try:
            return float(get_snapshot(str(account_id)).cash)
        except Exception:
            return 0.0

    def _service_operator(self, actor: object, service: Mapping[str, Any]) -> bool:
        return same_identity(actor, service.get("controller_id"))

    def ensure_default_agency(self, *, now: object | None = None) -> dict[str, Any]:
        """Register the default issuing officer and independent review seat.

        Never creates money: both service accounts are created with zero cash
        and must be funded through real existing accounts / contracts.  The
        default issuer has ``bond_account = registry:default:bond`` and
        ``operating_account = registry:default:operating``; the independent
        reviewer ``registry:review`` has its own operating account.
        """
        store.ensure_schema()
        now_dt = _now(now)
        now_iso = _iso(now_dt)
        with _atomic_write():
            issuer = _load_service(DEFAULT_SERVICE_ID)
            if issuer is None:
                self._ensure_account("registry:default:bond", "service")
                self._ensure_account("registry:default:operating", "service")
                store.insert_row(
                    store.TABLE_SERVICES,
                    {
                        "service_id": DEFAULT_SERVICE_ID,
                        "display_name": "登记局驻场核验官",
                        "kind": SERVICE_KIND_DEFAULT_NPC,
                        "controller_id": DEFAULT_SERVICE_ID,
                        "status": SERVICE_ACTIVE,
                        "protocol_version": DEFAULT_PROTOCOL_VERSION,
                        "capabilities_json": [MODE_PERIODIC, MODE_EXCEPTION, MODE_NO_OBJECTION],
                        "domains_json": ["*"],
                        "pricing_json": {"one_time_fee": 0.0, "currency": "CASH"},
                        "bond_account": "registry:default:bond",
                        "operating_account": "registry:default:operating",
                        "liability_limit": 0.0,
                        "adapter_id": "offline:deterministic",
                        "reviewer_service_id": DEFAULT_REVIEWER_ID,
                        "terms_json": {
                            "role": "ISSUER",
                            "supported_protocols": [DEFAULT_PROTOCOL_VERSION],
                            "contract_continuity": (
                                "Issued statements remain attributable to the stable institution "
                                "identity after operator/model/connection changes."
                            ),
                        },
                        "metadata_json": {
                            "persona": "登记局驻场核验官",
                            "disclosure": "default institution for first-round play; not a monopoly",
                        },
                        "created_at": now_iso,
                        "updated_at": now_iso,
                    },
                )
                self._emit(
                    "attestation.service_registered",
                    actor_id=DEFAULT_SERVICE_ID,
                    payload={"service_id": DEFAULT_SERVICE_ID, "kind": SERVICE_KIND_DEFAULT_NPC},
                    now=now_dt,
                )
                issuer = _load_service(DEFAULT_SERVICE_ID)
            reviewer = _load_service(DEFAULT_REVIEWER_ID)
            if reviewer is None:
                self._ensure_account("registry:review:operating", "service")
                self._ensure_account("registry:review:bond", "service")
                store.insert_row(
                    store.TABLE_SERVICES,
                    {
                        "service_id": DEFAULT_REVIEWER_ID,
                        "display_name": "登记局独立复核席",
                        "kind": SERVICE_KIND_DEFAULT_REVIEWER,
                        "controller_id": DEFAULT_REVIEWER_ID,
                        "status": SERVICE_ACTIVE,
                        "protocol_version": DEFAULT_PROTOCOL_VERSION,
                        "capabilities_json": ["REVIEW"],
                        "domains_json": ["*"],
                        "pricing_json": {"currency": "CASH"},
                        "bond_account": "registry:review:bond",
                        "operating_account": "registry:review:operating",
                        "liability_limit": 0.0,
                        "adapter_id": "offline:deterministic",
                        "reviewer_service_id": None,
                        "terms_json": {
                            "role": "REVIEWER",
                            "independence": "separate service identity and adapter context from the issuing officer",
                        },
                        "metadata_json": {"persona": "独立复核席 D"},
                        "created_at": now_iso,
                        "updated_at": now_iso,
                    },
                )
                self._emit(
                    "attestation.service_registered",
                    actor_id=DEFAULT_REVIEWER_ID,
                    payload={"service_id": DEFAULT_REVIEWER_ID, "kind": SERVICE_KIND_DEFAULT_REVIEWER},
                    now=now_dt,
                )
                reviewer = _load_service(DEFAULT_REVIEWER_ID)
        return {"issuer": self._service_profile(issuer), "reviewer": self._service_profile(reviewer)}

    def register_service(
        self,
        *,
        operator_id: str,
        service_id: str | None = None,
        display_name: str | None = None,
        pricing: Mapping[str, Any] | None = None,
        capabilities: Sequence[str] | None = None,
        domains: Sequence[str] | None = None,
        bond_account: str | None = None,
        operating_account: str | None = None,
        liability_limit: float | None = None,
        adapter_id: str | None = None,
        reviewer_service_id: str | None = DEFAULT_REVIEWER_ID,
        terms: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Register a player agency using the same interface as the default one.

        Idempotent when replayed by the same operator with the same service id.
        The service accounts start at zero; funding must come from real
        existing accounts/contracts.
        """
        store.ensure_schema()
        now_dt = _now(now)
        now_iso = _iso(now_dt)
        operator = _normalize_identity(operator_id, name="operator_id")
        if operator.startswith("system:"):
            raise AttestationValidationError("system identities cannot register a player service")
        default_id = None
        if not service_id:
            plain = operator[len("user:") :] if operator.startswith("user:") else operator
            default_id = f"agency:{plain}"
        sid = normalize_identity(service_id or default_id)
        if not sid:
            raise AttestationValidationError("service_id is required")
        if sid.startswith("registry:") or sid.startswith("system:"):
            raise AttestationValidationError("registry:/system: service ids are reserved")
        capabilities_norm = [str(c).strip().upper() for c in (capabilities or [MODE_PERIODIC, MODE_EXCEPTION, MODE_NO_OBJECTION])]
        for capability in capabilities_norm:
            if capability not in MODES and capability != "REVIEW":
                raise AttestationValidationError(f"unsupported capability: {capability}")
        with _atomic_write():
            existing = _load_service(sid)
            if existing is not None:
                if not same_identity(existing.get("controller_id"), operator):
                    raise AttestationConflictError("service id is already registered by another operator")
                return {"service": self._service_profile(existing), "idempotent": True}
            bond = normalize_account(bond_account or f"{sid}:bond")
            operating = normalize_account(operating_account or f"{sid}:operating")
            self._ensure_account(bond, "service")
            self._ensure_account(operating, "service")
            store.insert_row(
                store.TABLE_SERVICES,
                {
                    "service_id": sid,
                    "display_name": str(display_name or sid),
                    "kind": SERVICE_KIND_PLAYER,
                    "controller_id": operator,
                    "status": SERVICE_ACTIVE,
                    "protocol_version": DEFAULT_PROTOCOL_VERSION,
                    "capabilities_json": capabilities_norm,
                    "domains_json": _str_list(domains, name="domains") or ["*"],
                    "pricing_json": dict(pricing or {"one_time_fee": 0.0, "currency": "CASH"}),
                    "bond_account": bond,
                    "operating_account": operating,
                    "liability_limit": _float_value(liability_limit, name="liability_limit", default=0.0),
                    "adapter_id": str(adapter_id or "offline:deterministic"),
                    "reviewer_service_id": (
                        normalize_identity(reviewer_service_id) if reviewer_service_id else None
                    ),
                    "terms_json": dict(terms or {}),
                    "metadata_json": dict(metadata or {}),
                    "created_at": now_iso,
                    "updated_at": now_iso,
                },
            )
            self._emit(
                "attestation.service_registered",
                actor_id=operator,
                payload={"service_id": sid, "kind": SERVICE_KIND_PLAYER, "controller_id": operator},
                now=now_dt,
            )
            created = _load_service(sid)
        return {"service": self._service_profile(created), "idempotent": False}

    def update_service(
        self,
        *,
        service_id: str,
        operator_id: str,
        pricing: Mapping[str, Any] | None = None,
        capabilities: Sequence[str] | None = None,
        domains: Sequence[str] | None = None,
        liability_limit: float | None = None,
        adapter_id: str | None = None,
        reviewer_service_id: str | None = None,
        terms: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
        now: object | None = None,
    ) -> dict[str, Any]:
        """Update a service's public offer terms; existing cases keep old terms."""
        store.ensure_schema()
        now_dt = _now(now)
        service = _load_service(service_id)
        if service is None or not self._service_operator(operator_id, service):
            _deny()
        if str(service.get("status")) == SERVICE_TERMINATED:
            raise AttestationStateError("a terminated service cannot be updated")
        updates: dict[str, Any] = {"updated_at": _iso(now_dt)}
        if pricing is not None:
            updates["pricing_json"] = _json_mapping(pricing, name="pricing")
        if capabilities is not None:
            caps = [str(c).strip().upper() for c in capabilities]
            for capability in caps:
                if capability not in MODES and capability != "REVIEW":
                    raise AttestationValidationError(f"unsupported capability: {capability}")
            updates["capabilities_json"] = caps
        if domains is not None:
            updates["domains_json"] = _str_list(domains, name="domains")
        if liability_limit is not None:
            updates["liability_limit"] = _float_value(liability_limit, name="liability_limit", default=0.0)
        if adapter_id is not None:
            updates["adapter_id"] = str(adapter_id)
        if reviewer_service_id is not None:
            updates["reviewer_service_id"] = normalize_identity(reviewer_service_id) or None
        if terms is not None:
            updates["terms_json"] = _json_mapping(terms, name="terms")
        if metadata is not None:
            updates["metadata_json"] = _json_mapping(metadata, name="metadata")
        with _atomic_write():
            store.update_row(store.TABLE_SERVICES, "service_id", service["service_id"], updates)
            self._emit(
                "attestation.service_updated",
                actor_id=operator_id,
                payload={"service_id": service["service_id"], "fields": sorted(updates)},
                now=now_dt,
            )
        return {"service": self._service_profile(_load_service(service["service_id"])), "idempotent": False}

    def begin_exit(
        self, *, service_id: str, operator_id: str, note: str = "", now: object | None = None
    ) -> dict[str, Any]:
        """Stop accepting new orders while existing cases keep being served."""
        store.ensure_schema()
        now_dt = _now(now)
        service = _load_service(service_id)
        if service is None or not self._service_operator(operator_id, service):
            _deny()
        if str(service.get("status")) == SERVICE_EXITING:
            return {"service": self._service_profile(service), "idempotent": True}
        if str(service.get("status")) == SERVICE_TERMINATED:
            raise AttestationStateError("service is already terminated")
        with _atomic_write():
            store.update_row(
                store.TABLE_SERVICES,
                "service_id",
                service["service_id"],
                {"status": SERVICE_EXITING, "updated_at": _iso(now_dt)},
            )
            self._emit(
                "attestation.service_exiting",
                actor_id=operator_id,
                payload={"service_id": service["service_id"], "note": note},
                now=now_dt,
            )
        return {"service": self._service_profile(_load_service(service["service_id"])), "idempotent": False}

    def complete_exit(
        self, *, service_id: str, operator_id: str, note: str = "", now: object | None = None
    ) -> dict[str, Any]:
        """Terminate the service; open cases fall to the agreed failure policy.

        No statement is fabricated and no funds are silently moved: periodic
        periods become ``NO_REPORT``, and open challenges/exception reviews
        become ``NO_REVIEW``/``INCOMPLETE`` when the scheduler next runs.
        """
        store.ensure_schema()
        now_dt = _now(now)
        service = _load_service(service_id)
        if service is None or not self._service_operator(operator_id, service):
            _deny()
        if str(service.get("status")) == SERVICE_TERMINATED:
            return {"service": self._service_profile(service), "idempotent": True}
        with _atomic_write():
            store.update_row(
                store.TABLE_SERVICES,
                "service_id",
                service["service_id"],
                {"status": SERVICE_TERMINATED, "updated_at": _iso(now_dt)},
            )
            self._emit(
                "attestation.service_exited",
                actor_id=operator_id,
                payload={"service_id": service["service_id"], "note": note},
                now=now_dt,
            )
        return {"service": self._service_profile(_load_service(service["service_id"])), "idempotent": False}

    def reactivate_service(
        self, *, service_id: str, operator_id: str, now: object | None = None
    ) -> dict[str, Any]:
        """Resume an exited/suspended service (recovery path, no history erased)."""
        store.ensure_schema()
        now_dt = _now(now)
        service = _load_service(service_id)
        if service is None or not self._service_operator(operator_id, service):
            _deny()
        if str(service.get("status")) == SERVICE_ACTIVE:
            return {"service": self._service_profile(service), "idempotent": True}
        if str(service.get("status")) == SERVICE_TERMINATED:
            raise AttestationStateError("terminated service identities are permanent")
        with _atomic_write():
            store.update_row(
                store.TABLE_SERVICES,
                "service_id",
                service["service_id"],
                {"status": SERVICE_ACTIVE, "updated_at": _iso(now_dt)},
            )
            self._emit(
                "attestation.service_reactivated",
                actor_id=operator_id,
                payload={"service_id": service["service_id"]},
                now=now_dt,
            )
        return {"service": self._service_profile(_load_service(service["service_id"])), "idempotent": False}

    def _service_profile(self, service: Mapping[str, Any] | None) -> dict[str, Any]:
        if service is None:
            _deny()
        bond = self._bond_capacity(service)
        return {
            "service_id": service["service_id"],
            "display_name": service["display_name"],
            "kind": service["kind"],
            "controller_id": service["controller_id"],
            "status": service["status"],
            "protocol_version": service["protocol_version"],
            "capabilities": list(service.get("capabilities") or []),
            "domains": list(service.get("domains") or []),
            "pricing": dict(service.get("pricing") or {}),
            "liability_limit": float(service.get("liability_limit") or 0.0),
            "adapter_id": service["adapter_id"],
            "reviewer_service_id": service.get("reviewer_service_id"),
            "bond": bond,
            "terms": dict(service.get("terms") or {}),
            "metadata": dict(service.get("metadata") or {}),
            "created_at": service["created_at"],
            "updated_at": service["updated_at"],
        }

    def get_service(self, service_id: str) -> dict[str, Any]:
        """Public service profile, including aggregate bond coverage."""
        store.ensure_schema(readonly=True)
        return self._service_profile(_load_service(service_id))

    def list_services(self) -> list[dict[str, Any]]:
        store.ensure_schema(readonly=True)
        rows = store.list_rows(store.TABLE_SERVICES, order_by="service_id ASC")
        return [self._service_profile(_decode(row, _SERVICE_JSON)) for row in rows]
