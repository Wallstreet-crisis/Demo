"""Canonical fact types, periods, results and provenance for fact verification.

Split out of :mod:`ifrontier.services.evidence_sources`.  This module holds the
pure, read-only definitions shared by the verifier and its sources:

* canonical fact types and result statuses, row/scan limits and query errors;
* identity/account/contract authorization helpers reusing ``account_authority``
  and ``explanations.access.contract_readable_by``;
* half-open period / as-of knowledge-cutoff normalization;
* deterministic provenance, coverage and result builders.

Nothing here reads or writes SQLite, appends events, advances a clock, calls a
model or performs an HTTP request.  ``evidence_sources`` re-exports these names
for backward compatibility.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from ifrontier.services.account_authority import (
    account_readable_by,
    normalize_account,
    normalize_identity,
)
from ifrontier.services.explanations.access import contract_readable_by
from ifrontier.services.game_time import economic_now, parse_time_utc

SCHEMA_VERSION = "fact-verification-v1"

FACT_ASSET_TRANSFER = "asset_transfer"
FACT_ACCOUNT_PAYMENT = "account_payment"
FACT_CONTRACT_EXECUTION = "contract_execution"
FACT_RIGHT_VALIDITY = "right_validity"
FACT_RIGHT_USAGE = "right_usage"
FACT_STATEMENT_ISSUED = "statement_issued"
FACT_NEWS_PUBLICATION = "news_publication"
FACT_COMPANY_REGISTRATION = "company_registration"
FACT_WORLD_EVENT = "world_event"

FACT_TYPES = (
    FACT_ASSET_TRANSFER,
    FACT_ACCOUNT_PAYMENT,
    FACT_CONTRACT_EXECUTION,
    FACT_RIGHT_VALIDITY,
    FACT_RIGHT_USAGE,
    FACT_STATEMENT_ISSUED,
    FACT_NEWS_PUBLICATION,
    FACT_COMPANY_REGISTRATION,
    FACT_WORLD_EVENT,
)

STATUS_CONFIRMED = "CONFIRMED"
STATUS_CONFIRMED_NOT_OCCURRED = "CONFIRMED_NOT_OCCURRED_WITHIN_COVERAGE"
STATUS_CONFIRMED_NOT_VALID = "CONFIRMED_NOT_VALID"
STATUS_CHECKED_NOT_FOUND = "CHECKED_NOT_FOUND"
STATUS_INSUFFICIENT = "INSUFFICIENT_EVIDENCE"
STATUS_RECORD_UNAVAILABLE = "RECORD_UNAVAILABLE"
STATUS_UNAUTHORIZED = "UNAUTHORIZED"
STATUS_NOT_YET_DUE = "NOT_YET_DUE"
STATUS_UNSUPPORTED = "UNSUPPORTED_FACT_TYPE"

STATUSES = (
    STATUS_CONFIRMED,
    STATUS_CONFIRMED_NOT_OCCURRED,
    STATUS_CONFIRMED_NOT_VALID,
    STATUS_CHECKED_NOT_FOUND,
    STATUS_INSUFFICIENT,
    STATUS_RECORD_UNAVAILABLE,
    STATUS_UNAUTHORIZED,
    STATUS_NOT_YET_DUE,
    STATUS_UNSUPPORTED,
)

MAX_LEDGER_ROWS = 2000
MAX_EVENT_ROWS = 5000
MAX_NEWS_VARIANTS = 200
MAX_DELIVERY_ROWS = 200
MAX_INVESTIGATE_LIMIT = 100
MAX_LEDGER_RESOLUTION = 250

_TERMINAL_CONTRACT_STATUSES = frozenset({"SETTLED", "DEFAULTED", "TERMINATED", "CANCELLED"})


class FactQueryError(ValueError):
    """Malformed fact query (missing required target field, bad period, ...)."""


class SourceUnavailable(RuntimeError):
    """An underlying table/source cannot be read without creating schema."""


class AdapterNotAvailable(RuntimeError):
    """A lazy plugin adapter is not importable/ready yet."""

    def __init__(self, info: Mapping[str, Any]) -> None:
        super().__init__("fact adapter not available")
        self.info = dict(info)


# ---------------------------------------------------------------------------
# Identity, authorization and JSON helpers
# ---------------------------------------------------------------------------


def identity_variants(value: object) -> set[str]:
    """Exact identity aliases (``alice``/``user:alice``), matching auth policy."""
    raw = normalize_identity(value)
    if not raw:
        return set()
    out = {raw}
    if raw.startswith("user:"):
        plain = raw[len("user:") :]
        if plain:
            out.add(plain)
    elif ":" not in raw:
        out.add(f"user:{raw}")
    return out


def identities_match(a: object, b: object) -> bool:
    return bool(identity_variants(a) & identity_variants(b))


def observer_key(observer: object) -> str:
    raw = normalize_identity(observer)
    return raw or "public"


def is_public_observer(observer: object) -> bool:
    return observer_key(observer) in {"public", "anonymous", "guest"}


def is_internal_observer(observer: object) -> bool:
    """Trusted internal/system identities used by host/audit/registry readers."""
    norm = normalize_identity(observer)
    return norm in {"system", "internal"} or norm.startswith(("system:", "internal:", "host:"))


def account_authorized(observer: object, account_id: object) -> bool:
    aid = normalize_account(account_id)
    if not aid:
        return False
    return any(account_readable_by(v, aid) for v in (identity_variants(observer) or {""}))


def contract_authorized(
    observer: object,
    contract_id: object,
    *,
    row: Any = None,
    events: Sequence[Mapping[str, Any]] | None = None,
) -> bool:
    cid = str(contract_id or "").strip()
    if not cid:
        return False
    variants = identity_variants(observer) or {""}
    return any(
        contract_readable_by(v, cid, row=row, events=events) for v in variants
    )


def canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str
    )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_iso(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        return parse_time_utc(value)
    except (ValueError, TypeError):
        return None


def resolve_as_of(value: object) -> datetime:
    if value is None:
        return economic_now()
    try:
        return parse_time_utc(value, name="as_of")
    except (ValueError, TypeError) as exc:
        raise FactQueryError(str(exc)) from exc


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Period / knowledge cutoff semantics
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Period:
    """Normalized occurrence window; occurrence membership is half-open when an
    explicit end is supplied and inclusive of ``as_of`` otherwise.

    ``as_of`` is always an inclusive knowledge cutoff: events/broadcasts/facts
    observed or occurring after it are never considered.  A requested end after
    ``as_of`` leaves the window not fully elapsed (``not_due``), so negative
    occurrence conclusions become ``NOT_YET_DUE`` rather than claims that the
    future did not happen.
    """

    requested_from: datetime | None
    requested_to: datetime | None
    window_from: datetime | None
    window_to: datetime
    end_inclusive: bool
    fully_elapsed: bool
    not_due: bool
    explicit: bool

    def includes(self, occurred_at: datetime | None) -> bool:
        if occurred_at is None:
            return False
        if occurred_at > self.window_to:
            return False
        if self.end_inclusive:
            if occurred_at > self.window_to:
                return False
        elif occurred_at >= self.window_to:
            return False
        if self.window_from is not None and occurred_at < self.window_from:
            return False
        return True

    def as_view(self) -> dict[str, Any]:
        return {
            "from": iso(self.requested_from),
            "to": iso(self.requested_to),
            "bounds": "half_open" if self.explicit and self.requested_to else "as_of_inclusive",
            "as_of_inclusive": True,
            "fully_elapsed": self.fully_elapsed,
            "not_yet_due": self.not_due,
        }

    def coverage_view(self) -> dict[str, Any]:
        return {
            "from": iso(self.window_from),
            "to": iso(self.window_to),
            "end_inclusive": self.end_inclusive,
            "fully_elapsed": self.fully_elapsed,
            "requested_from": iso(self.requested_from),
            "requested_to": iso(self.requested_to),
        }


def normalize_period(period: Mapping[str, Any] | None, as_of: datetime) -> Period:
    if period is None:
        return Period(None, None, None, as_of, True, True, False, False)
    if not isinstance(period, Mapping):
        raise FactQueryError("period must be a mapping with optional from/to")
    raw_from = period.get("from")
    raw_to = period.get("to")
    from_dt = None if raw_from in (None, "") else parse_iso(raw_from)
    to_dt = None if raw_to in (None, "") else parse_iso(raw_to)
    if raw_from not in (None, "") and from_dt is None:
        raise FactQueryError("period.from is not a valid timestamp")
    if raw_to not in (None, "") and to_dt is None:
        raise FactQueryError("period.to is not a valid timestamp")
    if from_dt is not None and to_dt is not None and from_dt >= to_dt:
        raise FactQueryError("period.from must be earlier than period.to")
    if to_dt is not None and to_dt <= as_of:
        return Period(from_dt, to_dt, from_dt, to_dt, False, True, False, True)
    if from_dt is not None and from_dt > as_of:
        return Period(from_dt, to_dt, from_dt, as_of, True, False, True, True)
    return Period(
        from_dt,
        to_dt,
        from_dt,
        as_of,
        True,
        to_dt is None,
        to_dt is not None and to_dt > as_of,
        True,
    )


# ---------------------------------------------------------------------------
# Result / provenance builders
# ---------------------------------------------------------------------------


def make_provenance(
    *,
    source_type: str,
    source_id: str | None,
    source_identity: Mapping[str, Any] | None = None,
    occurred_at: object = None,
    observed_at: object = None,
    acquired_at: object = None,
    disclosed_at: object = None,
    visibility: str = "room",
    authorization_scope: str = "observer",
    version: Any = None,
    relation: str | None = None,
    supersedes: Any = None,
    corrects: Any = None,
    superseded_by: Any = None,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "source_type": str(source_type),
        "source_id": None if source_id is None else str(source_id),
        "source_identity": dict(source_identity or {}),
        "occurred_at": iso(occurred_at) if isinstance(occurred_at, datetime) else occurred_at,
        "observed_at": iso(observed_at) if isinstance(observed_at, datetime) else observed_at,
        "acquired_at": iso(acquired_at) if isinstance(acquired_at, datetime) else acquired_at,
        "disclosed_at": iso(disclosed_at) if isinstance(disclosed_at, datetime) else disclosed_at,
        "visibility": str(visibility),
        "authorization_scope": str(authorization_scope),
        "version": version,
        "relation": relation,
        "supersedes": supersedes,
        "corrects": corrects,
        "superseded_by": superseded_by,
        "details": dict(details or {}),
    }


def make_coverage(
    *,
    scope: str | None,
    complete: bool,
    period: Period,
    sources: Sequence[Mapping[str, Any]] = (),
    gaps: Sequence[str] = (),
    notes: Sequence[str] = (),
    redacted: bool = False,
    authorization_scope: str = "observer",
    limits: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "scope": scope,
        "complete": bool(complete),
        "window": period.coverage_view(),
        "sources": [dict(item) for item in sources],
        "gaps": list(dict.fromkeys(str(g) for g in gaps)),
        "notes": list(notes),
        "redacted": bool(redacted),
        "authorization_scope": str(authorization_scope),
        "limits": dict(limits or {}),
    }


def _determination(status: str) -> str:
    if status == STATUS_CONFIRMED:
        return "affirmative"
    if status in {STATUS_CONFIRMED_NOT_OCCURRED, STATUS_CONFIRMED_NOT_VALID}:
        return "negative"
    if status == STATUS_UNAUTHORIZED:
        return "denied"
    if status == STATUS_NOT_YET_DUE:
        return "pending"
    if status == STATUS_UNSUPPORTED:
        return "unsupported"
    return "indeterminate"


def build_result(
    *,
    fact_type: str,
    observer: object,
    target: Mapping[str, Any],
    period: Period,
    as_of: datetime,
    status: str,
    detail: Mapping[str, Any] | None = None,
    provenance: Sequence[Mapping[str, Any]] = (),
    coverage: Mapping[str, Any] | None = None,
    unknowns: Sequence[str] = (),
    summary: str = "",
    next_queries: Sequence[Mapping[str, Any]] = (),
    audience: str | None = None,
    occurred: bool | None = None,
    claim_true: bool | None = None,
    reason_code: str | None = None,
) -> dict[str, Any]:
    obs = observer_key(observer)
    object_view = dict(target)
    q = {
        "schema_version": SCHEMA_VERSION,
        "fact_type": fact_type,
        "object": object_view,
        "period": period.as_view(),
        "as_of": iso(as_of),
        "observer": obs,
    }
    cov = dict(coverage) if coverage is not None else make_coverage(
        scope=None, complete=False, period=period, gaps=["not_evaluated"]
    )
    cov.setdefault("window", period.coverage_view())
    items = [dict(item) for item in provenance]
    return {
        "schema_version": SCHEMA_VERSION,
        "query_id": "fv_" + _sha(canonical_json(q)),
        "fact_type": fact_type,
        "object": object_view,
        "period": period.as_view(),
        "as_of": iso(as_of),
        "audience": audience or ("public" if is_public_observer(obs) else "observer"),
        "status": status,
        "reason_code": reason_code,
        "outcome": {
            "occurred": occurred,
            "claim_true": claim_true,
            "determination": _determination(status),
        },
        "detail": dict(detail or {}),
        "provenance": items,
        "source_count": len({(p.get("source_type"), p.get("source_id")) for p in items}),
        "coverage": cov,
        "unknowns": list(unknowns),
        "explanation": {"summary": summary, "unknowns": list(unknowns)},
        "next_queries": [dict(q) for q in next_queries],
    }


def denied_result(
    *,
    fact_type: str,
    observer: object,
    target: Mapping[str, Any],
    period: Period,
    as_of: datetime,
    audience: str | None = None,
) -> dict[str, Any]:
    """Generic denial; the same shape is returned for unauthorized and missing
    objects so the verifier is not an existence oracle."""
    return build_result(
        fact_type=fact_type,
        observer=observer,
        target=target,
        period=period,
        as_of=as_of,
        status=STATUS_UNAUTHORIZED,
        detail={"withheld": True},
        provenance=[],
        coverage=make_coverage(
            scope=None,
            complete=False,
            period=period,
            sources=[],
            gaps=["not_authorized"],
            redacted=True,
            authorization_scope="none",
        ),
        unknowns=["requester is not authorized to verify this fact"],
        summary="No authorized evidence is available for this request.",
        audience=audience,
        reason_code="not_authorized",
    )
