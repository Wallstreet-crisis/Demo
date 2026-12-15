"""Trusted company facts and the boundary between internal evidence and disclosure.

This module is the only supported production entry point for changing an
issuer's operating state from a verified event.  A caller must already have
verified the underlying source (for example a company-bound due-payment receipt
or a confirmed world event with a stable event/receipt ID); it then supplies
the source type, event/receipt ID, company binding, state, logical occurrence
time and reason.  News text, trade direction, market quotes, LLM guesses and a
player's own contract default are not trusted sources and are rejected.

Writes are separated from public disclosure:

* ``company_facts`` is the internal evidence log.  It records both the logical
  occurrence time (``occurred_at``) and the technical ingestion time
  (``recorded_at``).
* ``company_disclosures`` holds approved public projections.  A fact never
  becomes public automatically.  Public history is filtered by the time the
  public became entitled to know (``disclosed_at``), so a later fact cannot
  rewrite what was already public for an earlier logical time.

External publication (news cards, WS broadcasts, bot reactions) is NOT wired
here.  A future publisher should consume :func:`list_publication_ready_disclosures`
or :func:`list_public_disclosures`, use ``disclosure_id`` as its idempotency
key, and must not read internal ``company_facts`` or news text as a state
source.

Internal history and point-in-time reconstruction are derived from trusted
``company_facts``.  Rows written by the legacy ``companies.record_state``
helper are not facts and only serve the existing state projection/tests.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator
from uuid import uuid4

from ifrontier.infra.sqlite import companies
from ifrontier.infra.sqlite.db import (
    get_connection,
    is_transaction_active,
    savepoint,
    transaction,
)

#: A due obligation of the issuer (bound to company_id/symbol) was paid or missed.
SOURCE_PAYMENT_RECEIPT = "PAYMENT_RECEIPT"
#: A world event was confirmed by its authoritative source with a stable event ID.
SOURCE_CONFIRMED_WORLD_EVENT = "CONFIRMED_WORLD_EVENT"

#: Only these verified source types may write company state.  Any other string
#: (e.g. NEWS_TEXT, TRADE_DIRECTION, LLM_GUESS, PLAYER_DEFAULT, RUMOUR,
#: MARKET_QUOTE) is rejected before any database write.
TRUSTED_SOURCE_TYPES = frozenset({SOURCE_PAYMENT_RECEIPT, SOURCE_CONFIRMED_WORLD_EVENT})


class CompanyFactError(companies.CompanyStateError):
    """Base class for rejected trusted-fact / disclosure operations."""


class CompanyFactValidationError(CompanyFactError):
    """Malformed fact, time, evidence or disclosure input."""


class UntrustedCompanyFactError(CompanyFactError):
    """The caller supplied a source type that is not allowed to write state."""


class CompanyFactConflictError(CompanyFactError):
    """The same fact/disclosure ID was replayed with different semantics."""


class CompanyFactBindingError(CompanyFactError):
    """The fact's company_id does not match the issuer binding for the symbol."""


class InvalidCompanyFactEvidenceError(CompanyFactError):
    """The source type cannot prove the requested state/transition."""


@dataclass(frozen=True)
class CompanyFactResult:
    """Outcome of an idempotent trusted-fact write."""

    event_id: str
    outcome: str  # APPLIED | CONFIRMED | LATE
    applied: bool  # True only when this call changed the current state
    idempotent: bool  # True when the same fact was already recorded
    current_state: str
    fact: dict[str, Any]


@dataclass(frozen=True)
class DisclosureResult:
    """Outcome of an idempotent disclosure approval."""

    disclosure: dict[str, Any]
    idempotent: bool


@contextmanager
def _atomic_write() -> Iterator[Any]:
    conn = get_connection()
    if is_transaction_active():
        with savepoint(conn):
            yield conn
    else:
        with transaction() as tx:
            yield tx


def _normalize_symbol(symbol: object) -> str:
    if not isinstance(symbol, str) or not symbol.strip():
        raise CompanyFactValidationError("symbol is required")
    return symbol.strip().upper()


def _normalize_event_id(event_id: object) -> str:
    if not isinstance(event_id, str) or not event_id.strip():
        raise CompanyFactValidationError("event_id is required")
    normalized = event_id.strip()
    if normalized.startswith("listing:"):
        raise CompanyFactValidationError("reserved company event id")
    return normalized


def _require_aware(value: object, *, name: str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise CompanyFactValidationError(f"{name} must be a timezone-aware ISO datetime") from exc
    else:
        raise CompanyFactValidationError(f"{name} must be a timezone-aware datetime")
    if dt.tzinfo is None:
        raise CompanyFactValidationError(f"{name} must be timezone-aware")
    return dt.astimezone(timezone.utc)


def _optional_cutoff(value: object, *, name: str) -> datetime | None:
    return None if value is None else _require_aware(value, name=name)


def _resolve_now(now: object) -> datetime:
    return datetime.now(timezone.utc) if now is None else _require_aware(now, name="now")


def _canonical_evidence(evidence: object) -> str:
    if evidence is None:
        evidence = {}
    if not isinstance(evidence, Mapping):
        raise CompanyFactValidationError("evidence must be a mapping")
    try:
        return json.dumps(
            dict(evidence),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise CompanyFactValidationError("evidence must be JSON-serializable") from exc


def _source_allows_state(source_type: str, target_state: str) -> bool:
    """Evidence type must be able to prove the claimed state at all."""
    if source_type == SOURCE_CONFIRMED_WORLD_EVENT:
        return target_state in companies.STATES
    if source_type == SOURCE_PAYMENT_RECEIPT:
        # A payment receipt proves an obligation was honored or missed; it does
        # not by itself prove distress, restructuring, liquidation or exit.
        return target_state in {"OPERATING", "DEFAULTED"}
    return False


def _source_allows_transition(source_type: str, current_state: str, target_state: str) -> bool:
    if source_type == SOURCE_CONFIRMED_WORLD_EVENT:
        return True
    if source_type == SOURCE_PAYMENT_RECEIPT:
        if target_state == "DEFAULTED":
            return True
        if target_state == "OPERATING":
            # A paid receipt can confirm ongoing operating status.  It cannot
            # by itself declare a rescue from distress, completion of a
            # restructuring or a cure of default: those need a confirmed world
            # event (no automatic rescue or free funding).
            return current_state == "OPERATING"
    return False


def _fact_row_to_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    try:
        evidence = json.loads(row.get("evidence_json") or "{}")
    except (TypeError, ValueError):
        evidence = {}
    if not isinstance(evidence, dict):
        evidence = {}
    return {
        "event_id": row["event_id"],
        "source_type": row["source_type"],
        "company_id": row["company_id"],
        "symbol": row["symbol"],
        "state": row["state"],
        "reason": row["reason"],
        "occurred_at": row["occurred_at"],
        "recorded_at": row["recorded_at"],
        "evidence": evidence,
        "outcome": row["outcome"],
        "state_seq": row["state_seq"],
    }


def _disclosure_row_to_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "disclosure_id": row["disclosure_id"],
        "event_id": row["event_id"],
        "symbol": row["symbol"],
        "state": row["state"],
        "reason": row["reason"],
        "occurred_at": row["occurred_at"],
        "disclosed_at": row["disclosed_at"],
        "recorded_at": row["recorded_at"],
        "approved_by": row["approved_by"],
    }


def _public_projection(row: Mapping[str, Any]) -> dict[str, Any]:
    """Fields an entitled public reader may see; never internal evidence."""
    return {
        "disclosure_id": row["disclosure_id"],
        "symbol": row["symbol"],
        "state": row["state"],
        "reason": row["reason"],
        "occurred_at": row["occurred_at"],
        "disclosed_at": row["disclosed_at"],
    }


def _fact_matches(
    row: Mapping[str, Any],
    *,
    source_type: str,
    company_id: str,
    symbol: str,
    state: str,
    reason: str,
    occurred_at: datetime,
    evidence_json: str,
) -> bool:
    prior_at = companies.parse_company_time(row["occurred_at"])
    return (
        str(row["source_type"]) == source_type
        and str(row["company_id"]) == company_id
        and str(row["symbol"]) == symbol
        and str(row["state"]) == state
        and str(row["reason"]) == reason
        and prior_at is not None
        and prior_at == occurred_at
        and str(row["evidence_json"]) == evidence_json
    )


def _disclosure_matches(
    row: Mapping[str, Any],
    *,
    state: str,
    reason: str,
    disclosed_at: datetime,
    approved_by: str,
) -> bool:
    prior_disclosed = companies.parse_company_time(row["disclosed_at"])
    return (
        str(row["state"]) == state
        and str(row["reason"]) == reason
        and prior_disclosed is not None
        and prior_disclosed == disclosed_at
        and str(row["approved_by"]) == approved_by
    )


def record_company_fact(
    *,
    event_id: str,
    source_type: str,
    company_id: str,
    symbol: str,
    state: str,
    occurred_at: datetime,
    reason: str,
    evidence: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> CompanyFactResult:
    """Record one verified company fact exactly once.

    ``event_id`` is the stable source event/receipt ID and is also the
    idempotency key in the room.  Replaying the same ID with the same semantics
    returns ``idempotent=True`` and never applies twice.  Changing any semantic
    field (including ``occurred_at``, source type, binding, state, reason or
    evidence) under the same ID is rejected.  ``now`` is the technical
    ingestion/collection time and is not part of the semantic identity.

    A fact whose ``occurred_at`` is older than the current state's logical time
    is stored with its original occurrence time and outcome ``LATE``; it never
    replaces the newer state.  After ``EXITED``, no new fact may change state;
    an older fact is retained as late evidence, while a new fact is rejected.
    """
    event_id = _normalize_event_id(event_id)
    if not isinstance(source_type, str) or source_type.strip() not in TRUSTED_SOURCE_TYPES:
        raise UntrustedCompanyFactError(
            f"source_type {source_type!r} is not a trusted company fact source"
        )
    source_type = source_type.strip()
    if not isinstance(company_id, str) or not company_id.strip():
        raise CompanyFactValidationError("company_id is required")
    company_id = company_id.strip()
    symbol = _normalize_symbol(symbol)
    if not isinstance(state, str) or state.strip() not in companies.STATES:
        raise CompanyFactValidationError("invalid company state")
    state = state.strip()
    if not isinstance(reason, str) or not reason.strip():
        raise CompanyFactValidationError("reason is required")
    reason = reason.strip()
    occurred_dt = _require_aware(occurred_at, name="occurred_at")
    recorded_dt = _resolve_now(now)
    occurred_iso = occurred_dt.isoformat()
    recorded_iso = recorded_dt.isoformat()
    evidence_json = _canonical_evidence(evidence)

    with _atomic_write() as conn:
        companies.acquire_company_write_lock(conn, symbol)

        existing = companies.get_company_fact(event_id)
        if existing is not None:
            if _fact_matches(
                existing,
                source_type=source_type,
                company_id=company_id,
                symbol=symbol,
                state=state,
                reason=reason,
                occurred_at=occurred_dt,
                evidence_json=evidence_json,
            ):
                current = companies.current_company(symbol)
                return CompanyFactResult(
                    event_id=event_id,
                    outcome=str(existing["outcome"]),
                    applied=False,
                    idempotent=True,
                    current_state=str(current["state"]) if current else str(existing["state"]),
                    fact=_fact_row_to_dict(existing),
                )
            raise CompanyFactConflictError(
                "the same company fact event_id was replayed with different semantics"
            )

        # A trusted fact may not silently adopt an event ID already used by a
        # legacy/non-fact history row; that would make its semantics ambiguous.
        if companies.get_company_history_event(event_id) is not None:
            raise CompanyFactConflictError(
                "event_id is already used by a non-fact company history event"
            )

        current = companies.current_company(symbol)
        if current is None:
            raise companies.CompanyNotFoundError("unknown company")
        current_state = str(current["state"])
        if str(current["company_id"]) != company_id:
            raise CompanyFactBindingError(
                "company_id does not match the registered issuer binding for this symbol"
            )
        if not _source_allows_state(source_type, state):
            raise InvalidCompanyFactEvidenceError(
                f"source {source_type} cannot evidence company state {state}"
            )

        current_at = companies.current_state_occurred_at(symbol)

        # EXITED is terminal.  Older evidence may be retained for history but
        # never reopens the issuer; newer facts are rejected outright.
        if current_state == "EXITED":
            if current_at is not None and occurred_dt < current_at:
                companies.insert_company_fact_row(
                    event_id=event_id,
                    source_type=source_type,
                    company_id=company_id,
                    symbol=symbol,
                    state=state,
                    reason=reason,
                    occurred_at=occurred_iso,
                    recorded_at=recorded_iso,
                    evidence_json=evidence_json,
                    outcome=companies.FACT_OUTCOME_LATE,
                    state_seq=None,
                )
                row = companies.get_company_fact(event_id)
                if row is None:
                    raise CompanyFactError("failed to persist company fact")
                return CompanyFactResult(
                    event_id=event_id,
                    outcome=companies.FACT_OUTCOME_LATE,
                    applied=False,
                    idempotent=False,
                    current_state=current_state,
                    fact=_fact_row_to_dict(row),
                )
            raise companies.CompanyAlreadyExitedError("company already exited")

        # Late facts keep their original logical time and never replace a newer
        # state.  Transition validity against the current state is not judged
        # for late evidence because the historical state may have differed.
        if current_at is not None and occurred_dt < current_at:
            companies.insert_company_fact_row(
                event_id=event_id,
                source_type=source_type,
                company_id=company_id,
                symbol=symbol,
                state=state,
                reason=reason,
                occurred_at=occurred_iso,
                recorded_at=recorded_iso,
                evidence_json=evidence_json,
                outcome=companies.FACT_OUTCOME_LATE,
                state_seq=None,
            )
            row = companies.get_company_fact(event_id)
            if row is None:
                raise CompanyFactError("failed to persist company fact")
            return CompanyFactResult(
                event_id=event_id,
                outcome=companies.FACT_OUTCOME_LATE,
                applied=False,
                idempotent=False,
                current_state=current_state,
                fact=_fact_row_to_dict(row),
            )

        if state not in companies.ALLOWED_TRANSITIONS.get(current_state, frozenset()):
            raise companies.InvalidCompanyTransitionError(
                f"transition {current_state} -> {state} is not allowed"
            )
        if not _source_allows_transition(source_type, current_state, state):
            raise InvalidCompanyFactEvidenceError(
                f"source {source_type} cannot evidence transition {current_state} -> {state}"
            )

        if state == current_state:
            companies.insert_company_fact_row(
                event_id=event_id,
                source_type=source_type,
                company_id=company_id,
                symbol=symbol,
                state=state,
                reason=reason,
                occurred_at=occurred_iso,
                recorded_at=recorded_iso,
                evidence_json=evidence_json,
                outcome=companies.FACT_OUTCOME_CONFIRMED,
                state_seq=None,
            )
            row = companies.get_company_fact(event_id)
            if row is None:
                raise CompanyFactError("failed to persist company fact")
            return CompanyFactResult(
                event_id=event_id,
                outcome=companies.FACT_OUTCOME_CONFIRMED,
                applied=False,
                idempotent=False,
                current_state=current_state,
                fact=_fact_row_to_dict(row),
            )

        applied = companies.record_state(
            symbol=symbol,
            state=state,
            event_id=event_id,
            reason=reason,
            now=occurred_dt,
        )
        if not applied:
            raise CompanyFactConflictError("company state change was not applied")
        updated = companies.current_company(symbol)
        state_seq = int(updated["seq"]) if updated else None
        companies.insert_company_fact_row(
            event_id=event_id,
            source_type=source_type,
            company_id=company_id,
            symbol=symbol,
            state=state,
            reason=reason,
            occurred_at=occurred_iso,
            recorded_at=recorded_iso,
            evidence_json=evidence_json,
            outcome=companies.FACT_OUTCOME_APPLIED,
            state_seq=state_seq,
        )
        row = companies.get_company_fact(event_id)
        if row is None:
            raise CompanyFactError("failed to persist company fact")
        return CompanyFactResult(
            event_id=event_id,
            outcome=companies.FACT_OUTCOME_APPLIED,
            applied=True,
            idempotent=False,
            current_state=str(updated["state"]) if updated else state,
            fact=_fact_row_to_dict(row),
        )


def approve_company_disclosure(
    *,
    event_id: str,
    approved_by: str,
    disclosed_at: datetime,
    public_state: str | None = None,
    public_reason: str | None = None,
    now: datetime | None = None,
) -> DisclosureResult:
    """Record an approved public projection for an existing internal fact.

    This function only stores the approved projection; it does not publish to
    news, WS or bots.  ``approved_by`` must identify the authorized approval
    workflow; callers are responsible for authenticating it.  Approvals are
    append-only and idempotent by ``event_id``.
    """
    event_id = _normalize_event_id(event_id)
    if not isinstance(approved_by, str) or not approved_by.strip():
        raise CompanyFactValidationError("approved_by is required")
    approved_by = approved_by.strip()
    disclosed_dt = _require_aware(disclosed_at, name="disclosed_at")
    recorded_dt = _resolve_now(now)
    disclosed_iso = disclosed_dt.isoformat()
    recorded_iso = recorded_dt.isoformat()

    fact = companies.get_company_fact(event_id)
    if fact is None:
        raise companies.CompanyNotFoundError("unknown company fact")
    occurred_dt = companies.parse_company_time(fact["occurred_at"])
    if occurred_dt is None:
        raise CompanyFactValidationError("stored fact has no valid occurred_at")
    if disclosed_dt < occurred_dt:
        raise CompanyFactValidationError("disclosed_at cannot precede the fact's occurred_at")
    state = fact["state"] if public_state is None else public_state
    if not isinstance(state, str) or state not in companies.STATES:
        raise CompanyFactValidationError("invalid public company state")
    reason = fact["reason"] if public_reason is None else public_reason
    if not isinstance(reason, str) or not reason.strip():
        raise CompanyFactValidationError("public_reason is required")
    reason = reason.strip()
    symbol = str(fact["symbol"])

    with _atomic_write() as conn:
        companies.acquire_company_write_lock(conn, symbol)
        # Re-read under the lock so a concurrent approval cannot be missed.
        fact = companies.get_company_fact(event_id)
        if fact is None:
            raise companies.CompanyNotFoundError("unknown company fact")
        existing = companies.get_company_disclosure(event_id)
        if existing is not None:
            if _disclosure_matches(
                existing,
                state=state,
                reason=reason,
                disclosed_at=disclosed_dt,
                approved_by=approved_by,
            ):
                return DisclosureResult(
                    disclosure=_disclosure_row_to_dict(existing), idempotent=True
                )
            raise CompanyFactConflictError(
                "the same company fact was already disclosed with different semantics"
            )
        # Opaque public ID: the internal source event/receipt ID must not leak
        # into public projections.  Idempotency is checked by event_id above.
        disclosure_id = f"public:{uuid4()}"
        companies.insert_company_disclosure_row(
            disclosure_id=disclosure_id,
            event_id=event_id,
            symbol=symbol,
            state=state,
            reason=reason,
            occurred_at=str(fact["occurred_at"]),
            disclosed_at=disclosed_iso,
            recorded_at=recorded_iso,
            approved_by=approved_by,
        )
        row = companies.get_company_disclosure(event_id)
        if row is None:
            raise CompanyFactError("failed to persist company disclosure")
        return DisclosureResult(
            disclosure=_disclosure_row_to_dict(row), idempotent=False
        )


def list_company_facts(
    symbol: str,
    *,
    as_of: datetime | None = None,
    known_by: datetime | None = None,
) -> list[dict[str, Any]]:
    """Internal fact history, ordered by original logical occurrence time.

    ``as_of`` filters by ``occurred_at <= as_of``; ``known_by`` filters by when
    the fact was acquired (``recorded_at <= known_by``).  Late facts therefore
    keep their original place in the logical timeline while ``known_by`` can
    reproduce what was known at an earlier time.
    """
    sym = _normalize_symbol(symbol)
    occurred_cutoff = _optional_cutoff(as_of, name="as_of")
    known_cutoff = _optional_cutoff(known_by, name="known_by")
    result: list[dict[str, Any]] = []
    for row in companies.list_company_fact_rows(sym):
        occurred = companies.parse_company_time(row["occurred_at"])
        recorded = companies.parse_company_time(row["recorded_at"])
        if occurred_cutoff is not None and (occurred is None or occurred > occurred_cutoff):
            continue
        if known_cutoff is not None and (recorded is None or recorded > known_cutoff):
            continue
        result.append(_fact_row_to_dict(row))
    return result


def list_disclosure_candidates(symbol: str) -> list[dict[str, Any]]:
    """Internal facts that have no approved public projection yet.

    This is an internal approval-workflow boundary.  Never send this output to
    a public feed: it includes company binding, source evidence and recording
    times.  It exists so an authorized workflow can decide what to disclose.
    """
    sym = _normalize_symbol(symbol)
    return [
        _fact_row_to_dict(row)
        for row in companies.list_undisclosed_company_fact_rows(sym)
    ]


def list_public_disclosures(
    symbol: str, *, as_of: datetime | None = None
) -> list[dict[str, Any]]:
    """Approved public history filtered by public entitlement time.

    A projection appears only when ``disclosed_at <= as_of`` (and the fact had
    occurred by then).  Facts that were never approved, or were approved later,
    are invisible for an earlier ``as_of``; later facts never rewrite what the
    public was already entitled to see.
    """
    sym = _normalize_symbol(symbol)
    cutoff = _optional_cutoff(as_of, name="as_of")
    result: list[dict[str, Any]] = []
    for row in companies.list_company_disclosure_rows(sym):
        disclosed = companies.parse_company_time(row["disclosed_at"])
        occurred = companies.parse_company_time(row["occurred_at"])
        if cutoff is not None:
            if disclosed is None or disclosed > cutoff:
                continue
            if occurred is None or occurred > cutoff:
                continue
        result.append(_public_projection(row))
    return result


def list_publication_ready_disclosures(
    *, as_of: datetime | None = None
) -> list[dict[str, Any]]:
    """Boundary for a future external publisher (news / WS / bots).

    External publication is NOT implemented in this module.  A future publisher
    should call this with its current logical time, publish only items whose
    ``disclosed_at <= as_of``, and deduplicate with ``disclosure_id``.  It must
    not read internal ``company_facts`` or infer state from news text.
    """
    cutoff = _optional_cutoff(as_of, name="as_of")
    result: list[dict[str, Any]] = []
    for row in companies.list_all_company_disclosure_rows():
        disclosed = companies.parse_company_time(row["disclosed_at"])
        occurred = companies.parse_company_time(row["occurred_at"])
        if cutoff is not None:
            if disclosed is None or disclosed > cutoff:
                continue
            if occurred is None or occurred > cutoff:
                continue
        result.append(_public_projection(row))
    return result


def get_company_state_at(
    symbol: str,
    *,
    as_of: datetime | None = None,
    audience: str = "internal",
) -> dict[str, Any] | None:
    """Reconstruct the state entitled to ``audience`` at logical time ``as_of``.

    Internal readers only see facts that had occurred and were recorded by
    ``as_of``; public readers only see approved disclosures whose
    ``disclosed_at <= as_of``.  State is selected by logical occurrence time,
    never by a later write or by today's current state.  Internal
    reconstruction reads trusted facts; legacy ``record_state`` history rows
    are not part of this view.
    """
    if audience not in {"internal", "public"}:
        raise CompanyFactValidationError("audience must be 'internal' or 'public'")
    sym = _normalize_symbol(symbol)
    cutoff = _optional_cutoff(as_of, name="as_of")

    if audience == "public":
        candidates: list[tuple[tuple[datetime, datetime, int], Mapping[str, Any]]] = []
        for row in companies.list_company_disclosure_rows(sym):
            occurred = companies.parse_company_time(row["occurred_at"])
            disclosed = companies.parse_company_time(row["disclosed_at"])
            if occurred is None or disclosed is None:
                continue
            if cutoff is not None and (occurred > cutoff or disclosed > cutoff):
                continue
            candidates.append(
                ((occurred, disclosed, int(row["disclosure_rowid"])), row)
            )
        if not candidates:
            return None
        _key, row = max(candidates, key=lambda item: item[0])
        return {
            "audience": "public",
            "symbol": sym,
            "state": row["state"],
            "disclosure_id": row["disclosure_id"],
            "occurred_at": row["occurred_at"],
            "disclosed_at": row["disclosed_at"],
        }

    internal_candidates: list[tuple[tuple[datetime, datetime, int], Mapping[str, Any]]] = []
    for row in companies.list_company_fact_rows(sym):
        occurred = companies.parse_company_time(row["occurred_at"])
        recorded = companies.parse_company_time(row["recorded_at"])
        if occurred is None or recorded is None:
            continue
        if cutoff is not None and (occurred > cutoff or recorded > cutoff):
            continue
        internal_candidates.append(
            ((occurred, recorded, int(row["fact_rowid"])), row)
        )
    if not internal_candidates:
        return None
    _key, row = max(internal_candidates, key=lambda item: item[0])
    return {
        "audience": "internal",
        "symbol": sym,
        "state": row["state"],
        "event_id": row["event_id"],
        "occurred_at": row["occurred_at"],
        "recorded_at": row["recorded_at"],
    }
