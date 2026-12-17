"""Shared constants, errors, pure helpers, JSON codecs and row loaders for attestation."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Iterator, Mapping, Sequence
import hashlib

from ifrontier.infra.sqlite.db import get_connection, is_transaction_active, savepoint, transaction
from ifrontier.services.account_authority import normalize_identity
from ifrontier.services.game_time import economic_now, parse_time_utc
from ifrontier.infra.sqlite import attestations as store


GENERIC_NOT_FOUND = "attestation resource not found or not accessible"
DEFAULT_SERVICE_ID = "registry:default"
DEFAULT_REVIEWER_ID = "registry:review"
DEFAULT_PROTOCOL_VERSION = "attest-v1"
SERVICE_ACTIVE = "ACTIVE"
SERVICE_EXITING = "EXITING"
SERVICE_SUSPENDED = "SUSPENDED"
SERVICE_TERMINATED = "TERMINATED"
QUOTE_REQUESTED = "REQUESTED"
QUOTE_OFFERED = "OFFERED"
QUOTE_ACCEPTED = "ACCEPTED"
QUOTE_REJECTED = "REJECTED"
QUOTE_WITHDRAWN = "WITHDRAWN"
QUOTE_EXPIRED = "EXPIRED"
CASE_OPEN = "OPEN"
CASE_UNDER_REVIEW = "UNDER_REVIEW"
CASE_AWAITING_MATERIAL = "AWAITING_MATERIAL"
CASE_ISSUED = "ISSUED"
CASE_CHALLENGED = "CHALLENGED"
CASE_SUPERSEDED = "SUPERSEDED"
CASE_CLOSED = "CLOSED"
CASE_AWAITING_SERVICE = "AWAITING_SERVICE"
_CASE_ACTIVE_STATES = {
    CASE_OPEN,
    CASE_UNDER_REVIEW,
    CASE_AWAITING_MATERIAL,
    CASE_ISSUED,
    CASE_CHALLENGED,
    CASE_AWAITING_SERVICE,
}
_CASE_TERMINAL_STATES = {CASE_CLOSED, CASE_SUPERSEDED}
MODE_PERIODIC = "PERIODIC"
MODE_EXCEPTION = "EXCEPTION"
MODE_NO_OBJECTION = "NO_OBJECTION"
MODES = {MODE_PERIODIC, MODE_EXCEPTION, MODE_NO_OBJECTION}
CONCLUSION_FOUND = "FOUND"
CONCLUSION_NOT_FOUND = "NOT_FOUND"
CONCLUSION_INCONCLUSIVE = "INCONCLUSIVE"
CONCLUSION_INSUFFICIENT = "INSUFFICIENT_MATERIAL"
CONCLUSION_INCOMPLETE = "INCOMPLETE"
CONCLUSION_NO_REPORT = "NO_REPORT"
CONCLUSION_DEFAULT_PASS = "DEFAULT_PASS"
CONCLUSIONS = {
    CONCLUSION_FOUND,
    CONCLUSION_NOT_FOUND,
    CONCLUSION_INCONCLUSIVE,
    CONCLUSION_INSUFFICIENT,
    CONCLUSION_INCOMPLETE,
    CONCLUSION_NO_REPORT,
    CONCLUSION_DEFAULT_PASS,
}
KIND_PERIOD_REPORT = "PERIOD_REPORT"
KIND_OPINION = "OPINION"
KIND_NO_OBJECTION_PASS = "NO_OBJECTION_PASS"
KIND_MISSING_REPORT = "MISSING_REPORT"
KIND_CORRECTION = "CORRECTION"
STATEMENT_KINDS = {
    KIND_PERIOD_REPORT,
    KIND_OPINION,
    KIND_NO_OBJECTION_PASS,
    KIND_MISSING_REPORT,
    KIND_CORRECTION,
}
CLAIM_ACTIVE = "ACTIVE"
CLAIM_SUPERSEDED = "SUPERSEDED"
CLAIM_WITHDRAWN = "WITHDRAWN"
CLAIM_EXPIRED = "EXPIRED"
MATERIAL_CASE_PARTIES = "CASE_PARTIES"
MATERIAL_SERVICE_ONLY = "SERVICE_ONLY"
MATERIAL_REVIEWER_ONLY = "REVIEWER_ONLY"
MATERIAL_PRIVATE = "PRIVATE"
MATERIAL_VISIBILITIES = {
    MATERIAL_CASE_PARTIES,
    MATERIAL_SERVICE_ONLY,
    MATERIAL_REVIEWER_ONLY,
    MATERIAL_PRIVATE,
}
CHALLENGE_OPEN = "OPEN"
CHALLENGE_UNDER_REVIEW = "UNDER_REVIEW"
CHALLENGE_UPHELD = "UPHELD"
CHALLENGE_OVERTURNED = "OVERTURNED"
CHALLENGE_INSUFFICIENT = "INSUFFICIENT_MATERIAL"
CHALLENGE_LATE = "LATE"
CHALLENGE_NO_REVIEW = "NO_REVIEW"
CHALLENGE_WITHDRAWN = "WITHDRAWN"
CHALLENGE_RULINGS = {
    CHALLENGE_UPHELD,
    CHALLENGE_OVERTURNED,
    CHALLENGE_INSUFFICIENT,
    CHALLENGE_LATE,
    CHALLENGE_NO_REVIEW,
}
_CHALLENGE_LIVE_STATES = {CHALLENGE_OPEN, CHALLENGE_UNDER_REVIEW}
SERVICE_KIND_DEFAULT_NPC = "DEFAULT_NPC"
SERVICE_KIND_DEFAULT_REVIEWER = "DEFAULT_REVIEWER"
SERVICE_KIND_PLAYER = "PLAYER"
RESERVATION_ACTIVE = "ACTIVE"
RESERVATION_RELEASED = "RELEASED"
RESERVATION_CONSUMED = "CONSUMED"


class AttestationError(ValueError):
    """Base error for the attestation prototype."""


class AttestationValidationError(AttestationError):
    """Malformed request or terms."""


class AttestationNotFoundError(AttestationError):
    """Generic denial used for both missing and unauthorised resources."""


class AttestationConflictError(AttestationError):
    """An idempotency key was reused with different semantics."""


class AttestationStateError(AttestationError):
    """The target is not in a state that permits this operation."""


class ServiceUnavailableError(AttestationStateError):
    """Service is exiting, suspended or terminated for this operation."""


class BondCapacityError(AttestationStateError):
    """The service's real bond account cannot cover the requested pledge."""


class PaymentError(AttestationStateError):
    """A real ledger transfer could not be applied."""


class ChallengeUnavailableError(AttestationStateError):
    """Challenge limit, eligibility or review mode blocks the filing."""


def _deny() -> None:
    raise AttestationNotFoundError(GENERIC_NOT_FOUND)


def identity_variants(value: object) -> set[str]:
    """Aliases treated as one identity (``alice`` == ``user:alice``)."""
    norm = normalize_identity(value)
    if not norm:
        return set()
    variants = {norm}
    if norm.startswith("user:"):
        plain = norm[len("user:") :]
        if plain:
            variants.add(plain)
    elif ":" not in norm:
        variants.add(f"user:{norm}")
    return variants


def same_identity(a: object, b: object) -> bool:
    return bool(identity_variants(a) & identity_variants(b))


def _identity_in(actor: object, candidates: Iterable[object]) -> bool:
    actor_variants = identity_variants(actor)
    if not actor_variants:
        return False
    for candidate in candidates or []:
        if actor_variants & identity_variants(candidate):
            return True
    return False


def _normalize_identity(value: object, *, name: str) -> str:
    norm = normalize_identity(value)
    if not norm:
        raise AttestationValidationError(f"{name} is required")
    if norm in {"public", "none", "null"}:
        raise AttestationValidationError(f"invalid {name}")
    return norm


def _parse_dt(value: object, *, name: str = "timestamp") -> datetime:
    try:
        return parse_time_utc(value, name=name)
    except ValueError as exc:
        raise AttestationValidationError(str(exc)) from exc


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _now(now: object | None = None) -> datetime:
    if now is None:
        return economic_now()
    return _parse_dt(now, name="now")


def _plus(iso_value: str, seconds: float) -> str:
    return _iso(_parse_dt(iso_value, name="base_time") + timedelta(seconds=float(seconds)))


def _canonical(value: Any) -> str:
    return store.canonical_json(value)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _float_value(value: Any, *, name: str, default: float = 0.0, minimum: float = 0.0) -> float:
    if value is None:
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise AttestationValidationError(f"{name} must be a number") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise AttestationValidationError(f"{name} must be finite")
    if number < minimum:
        raise AttestationValidationError(f"{name} must be >= {minimum}")
    return float(number)


def _int_value(value: Any, *, name: str, default: int = 0, minimum: int = 0) -> int:
    if value is None or value == "":
        return int(default)
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise AttestationValidationError(f"{name} must be an integer") from exc
    if number < minimum:
        raise AttestationValidationError(f"{name} must be >= {minimum}")
    return int(number)


def _bool_value(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _str_list(value: Any, *, name: str = "list") -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw: Sequence[Any] = [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw = list(value)
    else:
        raise AttestationValidationError(f"{name} must be a list")
    out: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def _json_mapping(value: Any, *, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise AttestationValidationError(f"{name} must be an object")
    return dict(value)


def _deep_merge(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), Mapping):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


@contextmanager
def _atomic_write() -> Iterator[Any]:
    """Use a transaction, or a savepoint when already inside one."""
    conn = get_connection()
    if is_transaction_active():
        with savepoint(conn):
            yield conn
    else:
        with transaction() as tx:
            yield tx


def _decode(row: Mapping[str, Any] | None, mapping: Mapping[str, tuple[str, Any]]) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    for column, (key, default) in mapping.items():
        out[key] = store.decode_json(out.get(column), default)
    return out


_SERVICE_JSON = {
    "capabilities_json": ("capabilities", []),
    "domains_json": ("domains", []),
    "pricing_json": ("pricing", {}),
    "terms_json": ("terms", {}),
    "metadata_json": ("metadata", {}),
}
_QUOTE_JSON = {
    "proposition_definition_json": ("proposition_definition", {}),
    "terms_json": ("terms", {}),
    "policy_json": ("policy", {}),
    "adapter_policy_json": ("adapter_policy", {}),
    "pricing_json": ("pricing", {}),
}
_CASE_JSON = {
    "proposition_definition_json": ("proposition_definition", {}),
    "terms_json": ("terms", {}),
    "policy_json": ("policy", {}),
    "adapter_policy_json": ("adapter_policy", {}),
    "metadata_json": ("metadata", {}),
}
_MATERIAL_JSON = {
    "content_json": ("content", {}),
    "authorized_readers_json": ("authorized_readers", []),
}
_CLAIM_JSON = {
    "basis_json": ("basis", {}),
    "evidence_refs_json": ("evidence_refs", []),
    "authorized_readers_json": ("authorized_readers", []),
}
_CHALLENGE_JSON = {
    "materials_json": ("materials", []),
    "ruling_json": ("ruling_detail", {}),
}
_DECISION_JSON = {
    "input_json": ("input", {}),
    "result_json": ("result", None),
}
_PAYMENT_JSON = {"metadata_json": ("metadata", {})}
_REVIEW_JSON = {"basis_json": ("basis", {})}


def _load_service(service_id: object) -> dict[str, Any] | None:
    return _decode(store.get_row(store.TABLE_SERVICES, "service_id", str(service_id or "")), _SERVICE_JSON)


def _load_quote(quote_id: object) -> dict[str, Any] | None:
    return _decode(store.get_row(store.TABLE_QUOTES, "quote_id", str(quote_id or "")), _QUOTE_JSON)


def _load_case(case_id: object) -> dict[str, Any] | None:
    return _decode(store.get_row(store.TABLE_CASES, "case_id", str(case_id or "")), _CASE_JSON)


def _load_material(material_id: object) -> dict[str, Any] | None:
    return _decode(store.get_row(store.TABLE_MATERIALS, "material_id", str(material_id or "")), _MATERIAL_JSON)


def _load_claim(claim_id: object) -> dict[str, Any] | None:
    return _decode(store.get_row(store.TABLE_CLAIMS, "claim_id", str(claim_id or "")), _CLAIM_JSON)


def _load_challenge(challenge_id: object) -> dict[str, Any] | None:
    return _decode(store.get_row(store.TABLE_CHALLENGES, "challenge_id", str(challenge_id or "")), _CHALLENGE_JSON)


def _load_decision(decision_key: object) -> dict[str, Any] | None:
    return _decode(store.get_row(store.TABLE_DECISIONS, "decision_key", str(decision_key or "")), _DECISION_JSON)


def _load_review(review_id: object) -> dict[str, Any] | None:
    return _decode(store.get_row(store.TABLE_REVIEWS, "review_id", str(review_id or "")), _REVIEW_JSON)
