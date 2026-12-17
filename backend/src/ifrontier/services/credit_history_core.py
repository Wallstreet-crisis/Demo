"""Shared constants, errors and identity/as-of helpers for credit history (P5).

Read-only: no writes, no adapter/model calls.  The public entry points live in
``credit_history``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from ifrontier.infra.sqlite import credit_history_read as reader
from ifrontier.services import credit_history_views as views
from ifrontier.services import attestation_world as world
from ifrontier.services.attestation_services import AttestationService
from ifrontier.services.game_time import economic_now, parse_time_utc

GENERIC_NOT_FOUND = "credit history resource not found or not accessible"
GUARANTEE_SCHEMA = "credit_guarantee_disclosure.v1"
MAX_LIMIT = 500
DEFAULT_LIMIT = 100


class CreditHistoryError(ValueError):
    """Base error for the credit-history read model."""


class CreditHistoryValidationError(CreditHistoryError):
    """Malformed observer/subject/time/pagination input."""


class CreditHistoryNotFoundError(CreditHistoryError):
    """Generic denial for missing and unauthorised/out-of-scope guarantee targets."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _resolve_as_of(as_of: object | None) -> tuple[datetime, str]:
    if as_of is None:
        return economic_now(), "economic_clock"
    try:
        dt = parse_time_utc(as_of, name="as_of")
    except ValueError as exc:
        raise CreditHistoryValidationError("as_of must be a valid ISO-8601 timestamp") from exc
    return dt, "explicit"


def _sanitize_claim_view(view: Mapping[str, Any], as_of_dt: datetime) -> dict[str, Any]:
    """Drop fields that point past the as_of cutoff (future corrections/withdrawals)."""
    claim = dict(view)
    validity = str(claim.get("validity_status") or "").upper()

    def _le(value: Any) -> bool:
        dt = views.parse_iso(value)
        return dt is not None and dt <= as_of_dt

    if validity != "SUPERSEDED" or not _le(claim.get("superseded_at")):
        claim["superseded_at"] = None
        claim["superseded_by_claim_id"] = None
    if validity != "WITHDRAWN" or not _le(claim.get("withdrawn_at")):
        claim["withdrawn_at"] = None
    if not _le(claim.get("disclosed_at")):
        claim["disclosed_at"] = None
    return claim


def _claim_is_visible_public(view: Mapping[str, Any], as_of_dt: datetime) -> bool:
    disclosed = views.parse_iso(view.get("disclosed_at"))
    return disclosed is not None and disclosed <= as_of_dt


def _resolve_subject(subject_id: object, services: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    raw = str(subject_id or "").strip()
    if not raw:
        raise CreditHistoryValidationError("subject_id is required")
    low = raw.lower()
    if low.startswith("company:"):
        symbol = low[len("company:") :].strip()
        if not symbol:
            raise CreditHistoryValidationError("company subject requires a symbol after 'company:'")
        canonical = f"company:{symbol.upper()}"
        return {
            "kind": "company",
            "canonical": canonical,
            "match_variants": {canonical.lower(), symbol.lower()},
            "company_symbol": symbol.upper(),
        }
    if low.startswith(("registry:", "agency:")) or low in services:
        return {"kind": "service", "canonical": low, "match_variants": {low}}
    if low.startswith("user:"):
        plain = low[len("user:") :]
        if not plain:
            raise CreditHistoryValidationError("user subject requires a name after 'user:'")
        return {"kind": "user", "canonical": low, "match_variants": {low, plain}}
    if any(ch in low for ch in ("\n", "\r", "\\", "/")):
        raise CreditHistoryValidationError("subject_id contains unsupported characters")
    return {"kind": "user", "canonical": f"user:{low}", "match_variants": {f"user:{low}", low}}


def _observer_variants(observer_id: object | None) -> set[str]:
    if observer_id is None:
        return set()
    return views.identity_variants(observer_id)


def _is_public_observer(observer_id: object | None, scope: str | None) -> bool:
    if observer_id is not None and str(observer_id).strip().lower() == "public":
        return True
    return str(scope or "AUTHORIZED").strip().upper() == "PUBLIC"


def _initialization_status(as_of_dt: datetime) -> dict[str, Any]:
    """Read-only current + as-of initialization status for credit-history views.

    No timestamps of the default registration are included so two rooms with
    identical visible records compare equal regardless of when each room
    happened to bootstrap its default world.
    """
    current = world.world_status()
    at_as_of = world.world_status_at_as_of(as_of_dt)
    missing = list(current.get("missing_tables") or [])
    status = str(current.get("status") or "not_initialized")
    at_status = str(at_as_of.get("status") or "not_initialized")
    if status == "not_initialized":
        note = world.NOT_INITIALIZED_CAVEAT
    elif at_status == "before_world_initialization":
        note = world.BEFORE_WORLD_INIT_CAVEAT
    elif status == "schema_ready":
        note = (
            "Attestation schema exists but the default certification agencies are not "
            "registered; reads never register them. An explicit room initialization is required."
        )
    else:
        note = "Attestation schema and default world are initialized; read paths write nothing."
    return {
        "status": status,
        "schema": "attestation",
        "schema_ready": bool(current.get("schema_ready")),
        "world_initialized": bool(current.get("world_initialized")),
        "missing_tables": missing,
        "default_agency": {
            "issuer": str((current.get("default_agency") or {}).get("issuer") or "unverified"),
            "reviewer": str((current.get("default_agency") or {}).get("reviewer") or "unverified"),
        },
        "as_of": _iso(as_of_dt),
        "at_as_of": {
            "status": at_status,
            "world_initialized": bool(at_as_of.get("world_initialized")),
            "issuer_registered_at_as_of": bool(at_as_of.get("issuer_registered_at_as_of")),
            "reviewer_registered_at_as_of": bool(at_as_of.get("reviewer_registered_at_as_of")),
        },
        "sources_not_initialized": missing,
        "note": note,
    }


def _initialization_caveats(initialization: Mapping[str, Any] | None) -> list[str]:
    if not initialization:
        return []
    out: list[str] = []
    if initialization.get("status") == "not_initialized":
        out.append(world.NOT_INITIALIZED_CAVEAT)
    elif (initialization.get("at_as_of") or {}).get("status") == "before_world_initialization":
        out.append(world.BEFORE_WORLD_INIT_CAVEAT)
    return out


def _uninitialized_access(observer_id: str | None, subject: Mapping[str, Any]) -> tuple[bool, bool]:
    """Whether observer access can be established without reading any table.

    Mirrors the self/internal/operator test of ``_collect_authorized`` for an
    empty room (no linked service profiles are readable without the schema).
    Returns ``(has_entitlement, is_self_or_operator)``.
    """
    if observer_id is None:
        return True, True
    observer_vars = _observer_variants(observer_id)
    is_self = bool(observer_vars & views.identity_variants(subject["canonical"]))
    return is_self, is_self


# ---------------------------------------------------------------------------
# Service directory / identity / lifecycle
# ---------------------------------------------------------------------------


def _service_directory(svc: AttestationService, as_of_dt: datetime | None = None) -> dict[str, dict[str, Any]]:
    """Readable service profiles registered at or before ``as_of_dt``.

    The directory drives subject-kind resolution and identity linking; a
    service registered after the requested cutoff must not appear as a service
    identity at an earlier view.  Non-prefixed custom service ids are the
    observable case (``registry:*``/``agency:*`` are prefixes by convention).
    """
    if not reader.table_exists("attestation_services"):
        return {}
    try:
        rows = svc.list_services()
    except ValueError:
        return {}
    except Exception as exc:  # missing/partial schema -> empty directory
        if world.is_schema_not_initialized_error(exc):
            return {}
        raise
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        sid = str(row.get("service_id") or "").strip().lower()
        if not sid:
            continue
        if as_of_dt is not None:
            created = views.parse_iso(row.get("created_at"))
            if created is None or created > as_of_dt:
                continue
        out[sid] = row
    return out


def _linked_profiles(subject: Mapping[str, Any], services: Mapping[str, Mapping[str, Any]], as_of_dt: datetime) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in services.values():
        created = views.parse_iso(row.get("created_at"))
        if created is None or created > as_of_dt:
            continue
        if subject["kind"] == "company":
            continue
        if subject["kind"] == "service":
            if str(row.get("service_id") or "").strip().lower() == subject["canonical"]:
                out.append(dict(row))
        else:
            controller = str(row.get("controller_id") or "").strip().lower()
            if controller and controller in views.identity_variants(subject["canonical"]):
                out.append(dict(row))
    out.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("service_id") or "")))
    return out


def _service_status_map(
    profiles: Sequence[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
    as_of_dt: datetime,
) -> dict[str, dict[str, Any]]:
    events_by_sid: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        payload = event.get("payload") if isinstance(event.get("payload"), Mapping) else {}
        sid = str(payload.get("service_id") or "").strip().lower()
        if sid:
            events_by_sid.setdefault(sid, []).append(dict(event))
    out: dict[str, dict[str, Any]] = {}
    for row in profiles:
        sid = str(row.get("service_id") or "").strip().lower()
        created = views.parse_iso(row.get("created_at"))
        updated = views.parse_iso(row.get("updated_at"))
        sid_events = sorted(events_by_sid.get(sid, []), key=lambda e: (views.parse_iso(e.get("occurred_at")) or datetime.max.replace(tzinfo=timezone.utc), int(e.get("commit_order") or 0)))
        before = [e for e in sid_events if (views.parse_iso(e.get("occurred_at")) or datetime.max.replace(tzinfo=timezone.utc)) <= as_of_dt]
        after_updates = [
            e for e in sid_events
            if (views.parse_iso(e.get("occurred_at")) or datetime.min.replace(tzinfo=timezone.utc)) > as_of_dt
            and str(e.get("logical_type")) == "attestation.service_updated"
        ]
        registered = bool(created is not None and created <= as_of_dt)
        if not registered:
            status, basis = "NOT_REGISTERED_AT_AS_OF", "created_after_as_of"
        elif before:
            status = "ACTIVE"
            for event in before:
                ltype = str(event.get("logical_type") or "")
                if ltype in {"attestation.service_registered", "attestation.service_reactivated"}:
                    status = "ACTIVE"
                elif ltype == "attestation.service_exiting":
                    status = "EXITING"
                elif ltype == "attestation.service_exited":
                    status = "TERMINATED"
            basis = "lifecycle_events"
        elif updated is not None and updated <= as_of_dt:
            status, basis = str(row.get("status") or "ACTIVE"), "row_updated_at_stable_at_as_of"
        else:
            status, basis = "UNKNOWN", "no_event_and_row_changed_after_as_of"
        out[sid] = {
            "registered_at_as_of": registered,
            "status_as_of": status,
            "status_basis": basis,
            "declared_limit_as_of_known": not after_updates,
            "events": sid_events,
        }
    return out


def _base_subject(
    subject: Mapping[str, Any],
    linked_profiles: Sequence[Mapping[str, Any]],
    statuses: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    kind = subject["kind"]
    canonical = subject["canonical"]
    identities: list[dict[str, Any]] = []
    service_ids: list[str] = []
    operator_ids: list[str] = []
    if kind == "company":
        identities.append({"identity": canonical, "role": "company", "source": "query_subject"})
        base_roles = ["company"]
    elif kind == "service":
        controller = None
        for row in linked_profiles:
            sid = str(row.get("service_id") or "")
            state = statuses.get(sid.lower(), {})
            identities.append(
                {
                    "identity": sid,
                    "role": "service",
                    "display_name": row.get("display_name"),
                    "service_kind": row.get("kind"),
                    "status_as_of": state.get("status_as_of"),
                    "source": "attestation_services.service_id",
                }
            )
            service_ids.append(sid.lower())
            controller = str(row.get("controller_id") or "").strip().lower() or controller
        if not linked_profiles:
            identities.append({"identity": canonical, "role": "service(query)", "source": "query_subject"})
        if controller and controller != canonical:
            identities.append({"identity": controller, "role": "operator", "source": "attestation_services.controller_id"})
            operator_ids.append(controller)
        elif controller:
            operator_ids.append(controller)
        base_roles = ["service"] + (["operator"] if controller and controller != canonical else [])
    else:
        identities.append({"identity": canonical, "role": "user", "source": "query_subject"})
        base_roles = ["user", "participant"]
        for row in linked_profiles:
            sid = str(row.get("service_id") or "")
            state = statuses.get(sid.lower(), {})
            identities.append(
                {
                    "identity": sid,
                    "role": "service_operated_by_subject",
                    "display_name": row.get("display_name"),
                    "service_kind": row.get("kind"),
                    "status_as_of": state.get("status_as_of"),
                    "source": "attestation_services.controller_id",
                }
            )
            service_ids.append(sid.lower())
        operator_ids.extend(sorted(views.identity_variants(canonical)))
    return {
        "subject_id": canonical,
        "kind": kind,
        "display_name": (
            str(linked_profiles[0].get("display_name"))
            if kind == "service" and linked_profiles
            else (subject.get("company_symbol") if kind == "company" else None)
        ),
        "company_symbol": subject.get("company_symbol"),
        "linked_identities": identities,
        "continuity": {
            "service_ids": sorted(set(service_ids)),
            "operator_ids": sorted(set(operator_ids)),
            "note": "Identity links come from public service-registry fields or records visible to this observer; private case/account mappings are not exposed.",
        },
        "roles": sorted(set(base_roles)),
        "_base_roles": base_roles,
    }


# ---------------------------------------------------------------------------
# Reservation state
# ---------------------------------------------------------------------------


def _reservation_state_as_of(reservation: Mapping[str, Any] | None, as_of_dt: datetime) -> dict[str, Any]:
    if not reservation:
        return {
            "status_as_of": "NOT_RECORDED",
            "reserved_as_of": None,
            "consumed_as_of": None,
            "released_as_of": None,
            "created_at": None,
            "closed_at_as_of": None,
            "note": "No bond reservation row was recorded/readable for this case; guarantee figures are not assumed.",
        }
    created = views.parse_iso(reservation.get("created_at"))
    closed = views.parse_iso(reservation.get("closed_at"))
    amount = float(reservation.get("amount") or 0.0)
    consumed = float(reservation.get("consumed_amount") or 0.0)
    released = float(reservation.get("released_amount") or 0.0)
    if created is None or created > as_of_dt:
        return {
            "status_as_of": "NOT_YET_CREATED",
            "reserved_as_of": 0.0,
            "consumed_as_of": 0.0,
            "released_as_of": 0.0,
            "created_at": views.iso(created),
            "closed_at_as_of": None,
            "note": "Reservation was not yet recorded at this cutoff.",
        }
    if closed is None or closed > as_of_dt:
        return {
            "status_as_of": "ACTIVE",
            "reserved_as_of": round(amount, 6),
            "consumed_as_of": 0.0,
            "released_as_of": 0.0,
            "created_at": views.iso(created),
            "closed_at_as_of": None,
            "note": "Pledge is active as of this cutoff; it is not spent and shares the bond account with other reservations.",
        }
    status = "CONSUMED" if consumed > 1e-9 else "RELEASED"
    return {
        "status_as_of": status,
        "reserved_as_of": 0.0,
        "consumed_as_of": round(consumed, 6),
        "released_as_of": round(released, 6),
        "created_at": views.iso(created),
        "closed_at_as_of": views.iso(closed),
        "note": "Reservation closed at or before this cutoff; consumed amount reflects recorded payouts/fees, released amount was unspent.",
    }


# ---------------------------------------------------------------------------
# Public data collection
# ---------------------------------------------------------------------------
