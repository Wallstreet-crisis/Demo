"""Shared primitives for evidence resolution (pure helpers, no I/O writes).

Moved verbatim from the former single ``news_evidence_sources`` module; the
public facade keeps the same names.  ``__all__`` intentionally includes the
internal helpers used by the sibling resolver modules.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services.account_authority import account_readable_by
from ifrontier.services.explanations.access import (
    EvidenceAccess,
    contract_readable_by,
    redact_condition_evidence,
    redact_rule_executed_payload,
    redact_transfer_evidence,
)
from ifrontier.services.game_time import economic_now, parse_time_utc

__all__ = [
    "STATUS_OK",
    "STATUS_UNAUTHORIZED",
    "STATUS_VERSION_NOT_FOUND",
    "STATUS_UNAVAILABLE",
    "STATUS_INSUFFICIENT_EVIDENCE",
    "STATUS_CONTRACT_LOCKED",
    "STATUS_CONFLICT",
    "STATUS_INVALID",
    "EVIDENCE_KINDS",
    "SHARING_VISIBILITIES",
    "PUBLIC_OBSERVERS",
    "_SYSTEM_AUTHORS",
    "_MAX_CHAIN",
    "_MAX_VARIANTS",
    "EvidenceError",
    "normalize_identity",
    "identity_variants",
    "is_public_observer",
    "identities_match",
    "_any_identity",
    "parse_dt",
    "iso",
    "now_dt",
    "now_iso",
    "canonical_json",
    "sha256_hex",
    "digest",
    "earliest",
    "_event_aliases",
    "_fetchall",
    "_fetchone",
    "_json_obj",
    "_json_list",
    "permission_map",
]


STATUS_OK = "OK"
STATUS_UNAUTHORIZED = "UNAUTHORIZED"
STATUS_VERSION_NOT_FOUND = "VERSION_NOT_FOUND"
STATUS_UNAVAILABLE = "UNAVAILABLE"
STATUS_INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
STATUS_CONTRACT_LOCKED = "CONTRACT_LOCKED"
STATUS_CONFLICT = "CONFLICT"
STATUS_INVALID = "INVALID"

EVIDENCE_KINDS = ("news_variant", "receipt", "attestation_claim", "chat_message", "declaration")
SHARING_VISIBILITIES = {
    "CASE": "CASE_PARTIES",
    "REVIEWER_ONLY": "REVIEWER_ONLY",
    "SERVICE_ONLY": "SERVICE_ONLY",
    "PRIVATE": "PRIVATE",
    "WITHHOLD": None,
}
PUBLIC_OBSERVERS = {"", "public", "anonymous", "observer:public"}
_SYSTEM_AUTHORS = {"", "system", "author", "gm", "registry", "registry:default", "registry:review"}
_MAX_CHAIN = 64
_MAX_VARIANTS = 200


class EvidenceError(Exception):
    """Expected evidence refusal carrying an explicit, non-leaking status."""

    def __init__(self, status: str, reason: str = "") -> None:
        super().__init__(reason or status)
        self.status = str(status or STATUS_UNAUTHORIZED)
        self.reason = str(reason or "")


# ---------------------------------------------------------------------------
# Identity / time / digest helpers
# ---------------------------------------------------------------------------


def normalize_identity(value: object) -> str:
    return str(value or "").strip().lower()


def identity_variants(value: object) -> set[str]:
    """Match the short/long account-id conventions used across the codebase."""
    raw = normalize_identity(value)
    if not raw:
        return set()
    out = {raw}
    if raw.startswith("user:"):
        out.add(raw[len("user:") :])
    else:
        out.add(f"user:{raw}")
    return out


def is_public_observer(value: object) -> bool:
    return normalize_identity(value) in PUBLIC_OBSERVERS


def identities_match(actor: object, candidate: object) -> bool:
    return bool(identity_variants(actor) & identity_variants(candidate))


def _any_identity(actor: object, candidates: Iterable[object]) -> bool:
    actor_ids = identity_variants(actor)
    if not actor_ids:
        return False
    for candidate in candidates:
        if actor_ids & identity_variants(candidate):
            return True
    return False


def parse_dt(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = parse_time_utc(value)
        except (TypeError, ValueError):
            try:
                dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
            except (TypeError, ValueError):
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso(value: object) -> str | None:
    dt = parse_dt(value)
    return dt.isoformat() if dt is not None else None


def now_dt(now: object | None = None) -> datetime:
    return parse_dt(now) if now is not None else economic_now()


def now_iso(now: object | None = None) -> str:
    dt = now_dt(now)
    return dt.isoformat() if dt is not None else economic_now().isoformat()


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def sha256_hex(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest(value: Any) -> str:
    return sha256_hex(canonical_json(value))


def earliest(values: Iterable[object]) -> str | None:
    parsed = [(parse_dt(v), v) for v in values]
    parsed = [(dt, raw) for dt, raw in parsed if dt is not None]
    if not parsed:
        return None
    return min(parsed, key=lambda pair: pair[0])[0].isoformat()


def _event_aliases(logical: str) -> tuple[str, ...]:
    logical = str(logical or "")
    return tuple(dict.fromkeys((logical, "EventType." + logical.replace(".", "_").upper())))


def _fetchall(sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    try:
        rows = get_connection().execute(sql, tuple(params)).fetchall()
    except sqlite3.OperationalError as exc:
        raise EvidenceError(STATUS_UNAVAILABLE, f"source store unavailable: {exc}") from exc
    return [dict(row) for row in rows]


def _fetchone(sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
    rows = _fetchall(sql, params)
    return rows[0] if rows else None


def _json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


def _json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return list(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return []
        return list(parsed) if isinstance(parsed, list) else []
    return []


# ---------------------------------------------------------------------------
# Shared permission map
# ---------------------------------------------------------------------------


def permission_map(
    *,
    read: bool,
    hold: bool,
    public_disclosure: bool,
    resale: bool,
) -> dict[str, bool]:
    """Distinct, non-implying rights for one referenced version.

    ``formal_verification`` (submit to a case) and ``contract_reference``
    (bind into a contract) require read access but are still separate actions
    that must be explicitly invoked; they never transfer ownership or make the
    material public.  ``public_disclosure`` and ``resale`` are independent
    originator/owner rights.
    """

    return {
        "read": bool(read),
        "hold": bool(hold),
        "formal_verification": bool(read),
        "contract_reference": bool(read),
        "public_disclosure": bool(public_disclosure),
        "resale": bool(resale),
    }


# ---------------------------------------------------------------------------
# News variant resolution
# ---------------------------------------------------------------------------
