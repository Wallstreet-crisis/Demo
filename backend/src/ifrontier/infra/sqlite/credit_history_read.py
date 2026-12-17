"""Read-only SQL helpers for the credit-history read model (P5).

Every function in this module issues ``SELECT`` statements only.  It never
creates tables, indexes, rows or events, never calls an adapter/model and
never mutates the room database.  Missing tables/columns and malformed legacy
JSON fail closed to an empty result so an old room can still be read.

The authoritative views for statements, cases, challenges and payments stay in
:mod:`ifrontier.services.attestation_services`; these helpers only *enumerate*
candidate ids or read existing rows (events, contracts, ledger entries, bond
reservations) that the public service API does not list.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable, Mapping, Sequence

from ifrontier.infra.sqlite.db import get_connection

_ATTESTATION_SERVICE_EVENT_TYPES = (
    "attestation.service_registered",
    "attestation.service_updated",
    "attestation.service_exiting",
    "attestation.service_exited",
    "attestation.service_reactivated",
)

_CONTRACT_EVENT_TYPES = (
    "contract.created",
    "contract.signed",
    "contract.joined",
    "contract.invited",
    "contract.proposal_created",
    "contract.proposal_approved",
    "contract.activated",
    "contract.rule_executed",
    "contract.defaulted",
    "contract.settled",
    "contract.suspended",
    "contract.terminated",
    "contract.amended",
)

_CHUNK = 400


def table_exists(name: str) -> bool:
    """Whether ``name`` exists in the current room DB (SELECT only)."""
    try:
        row = get_connection().execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (str(name),),
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _decode_json_list(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw if str(item or "").strip()]
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if str(item or "").strip()]


def _decode_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _row_dict(row: Any) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def logical_event_type(raw: Any) -> str:
    """Normalise both persisted contract spellings to ``contract.<name>``.

    Attestation events are emitted as plain strings (``attestation.*``) while
    contract payloads serialize the ``EventType`` enum as
    ``EventType.CONTRACT_*``.  Read paths treat both as the canonical logical
    type; unknown values are returned trimmed/lowercased unchanged.
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.startswith("EventType."):
        # Enum names are stored as ``EventType.CONTRACT_RULE_EXECUTED`` while
        # their values are ``contract.rule_executed``: only the first segment
        # separator becomes a dot; later underscores belong to the event name.
        # The old ``replace("_", ".")`` turned multi-word contract events into
        # ``contract.rule.executed`` and silently dropped them from replay.
        name = text[len("EventType.") :].upper()
        if name.startswith("CONTRACT_"):
            return "contract." + name[len("CONTRACT_") :].lower()
        return name.lower().replace("_", ".")
    return text.lower() if "." in text else text


def _parse_event_row(row: Any) -> dict[str, Any]:
    payload = _decode_json_obj(row["payload_json"] if "payload_json" in row.keys() else {})
    actor = _decode_json_obj(row["actor_json"] if "actor_json" in row.keys() else {})
    raw_type = str(row["event_type"] or "")
    out = {
        "event_id": str(row["event_id"]),
        "event_type": raw_type,
        "logical_type": logical_event_type(raw_type),
        "occurred_at": str(row["occurred_at"]),
        "commit_order": int(row["commit_order"]) if "commit_order" in row.keys() and row["commit_order"] is not None else None,
        "contract_id": row["contract_id"] if "contract_id" in row.keys() else None,
        "actor": actor,
        "payload": payload,
    }
    return out


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


def load_service_events(service_ids: Iterable[str]) -> list[dict[str, Any]]:
    """Lifecycle events for the given services, ordered by commit order."""
    wanted = {str(s).strip().lower() for s in service_ids if str(s or "").strip()}
    if not wanted or not table_exists("events"):
        return []
    marks = ",".join("?" for _ in _ATTESTATION_SERVICE_EVENT_TYPES)
    try:
        rows = get_connection().execute(
            "SELECT rowid AS commit_order, event_id, event_type, occurred_at, "
            "payload_json, actor_json, contract_id FROM events "
            f"WHERE event_type IN ({marks}) ORDER BY rowid ASC",
            _ATTESTATION_SERVICE_EVENT_TYPES,
        ).fetchall()
    except sqlite3.Error:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        event = _parse_event_row(row)
        payload = event["payload"]
        sid = str(payload.get("service_id") or "").strip().lower()
        if not sid:
            actor_id = str((event.get("actor") or {}).get("user_id") or "").strip().lower()
            if actor_id not in wanted:
                continue
        elif sid not in wanted:
            continue
        out.append(event)
    return out


def load_contract_candidates(identity_variants: Iterable[str]) -> list[dict[str, Any]]:
    """Contracts whose JSON party fields may mention one of the identities.

    Over-matching is deliberate (SQL substring prefilter); the caller parses the
    JSON and applies exact identity matching and readability checks.
    """
    variants = sorted({str(v).strip().lower() for v in identity_variants if str(v or "").strip()})
    if not variants or not table_exists("contracts"):
        return []
    fields = ("parties_json", "required_signers_json", "signed_parties_json", "invited_parties_json")
    text_clauses: list[str] = []
    params: list[Any] = []
    for value in variants:
        for field in fields:
            text_clauses.append(f"instr(lower(COALESCE({field}, '')), ?) > 0")
            params.append(value)
        text_clauses.append("lower(COALESCE(creator_id, '')) = ?")
        params.append(value)
    try:
        rows = get_connection().execute(
            "SELECT * FROM contracts WHERE " + " OR ".join(text_clauses),
            tuple(params),
        ).fetchall()
    except sqlite3.Error:
        return []
    out: list[dict[str, Any]] = []
    for row in rows:
        raw = _row_dict(row)
        raw["parties"] = _decode_json_list(raw.get("parties_json"))
        raw["required_signers"] = _decode_json_list(raw.get("required_signers_json"))
        raw["signed_parties"] = _decode_json_list(raw.get("signed_parties_json"))
        raw["invited_parties"] = _decode_json_list(raw.get("invited_parties_json"))
        raw["terms"] = _decode_json_obj(raw.get("terms_json"))
        raw["creator_id"] = str(raw.get("creator_id") or "").strip().lower() or None
        out.append(raw)
    out.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("contract_id") or "")))
    return out


def load_contract_events(contract_ids: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
    """All stored events for the given contracts, grouped and commit-ordered."""
    ids = [str(cid) for cid in dict.fromkeys(contract_ids) if str(cid or "").strip()]
    out: dict[str, list[dict[str, Any]]] = {cid: [] for cid in ids}
    if not ids or not table_exists("events"):
        return out
    for start in range(0, len(ids), _CHUNK):
        chunk = ids[start : start + _CHUNK]
        marks = ",".join("?" for _ in chunk)
        try:
            rows = get_connection().execute(
                "SELECT rowid AS commit_order, event_id, event_type, occurred_at, "
                "payload_json, actor_json, contract_id FROM events "
                f"WHERE contract_id IN ({marks}) ORDER BY rowid ASC",
                tuple(chunk),
            ).fetchall()
        except sqlite3.Error:
            continue
        for row in rows:
            event = _parse_event_row(row)
            cid = str(event.get("contract_id") or "")
            if cid in out:
                out[cid].append(event)
    return out


def load_contract_proposals(contract_ids: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
    """Proposal rows (type + current approvals) for contract status replay."""
    ids = [str(cid) for cid in dict.fromkeys(contract_ids) if str(cid or "").strip()]
    out: dict[str, list[dict[str, Any]]] = {cid: [] for cid in ids}
    if not ids or not table_exists("proposals"):
        return out
    for start in range(0, len(ids), _CHUNK):
        chunk = ids[start : start + _CHUNK]
        marks = ",".join("?" for _ in chunk)
        try:
            rows = get_connection().execute(
                f"SELECT * FROM proposals WHERE contract_id IN ({marks}) ORDER BY created_at ASC, proposal_id ASC",
                tuple(chunk),
            ).fetchall()
        except sqlite3.Error:
            continue
        for row in rows:
            raw = _row_dict(row)
            out.setdefault(str(raw.get("contract_id")), []).append(raw)
    return out


def load_service_accounts(service_ids: Iterable[str]) -> dict[str, dict[str, str]]:
    """Bond/operating account ids for services (for observer-authorised attribution).

    Only called when the observer is the service operator or internal; public
    and third-party views never receive operating account ids from here.
    """
    ids = [str(s).strip().lower() for s in dict.fromkeys(service_ids) if str(s or "").strip()]
    out: dict[str, dict[str, str]] = {}
    if not ids or not table_exists("attestation_services"):
        return out
    marks = ",".join("?" for _ in ids)
    try:
        rows = get_connection().execute(
            "SELECT service_id, controller_id, bond_account, operating_account "
            f"FROM attestation_services WHERE lower(service_id) IN ({marks})",
            tuple(ids),
        ).fetchall()
    except sqlite3.Error:
        return out
    for row in rows:
        out[str(row["service_id"]).strip().lower()] = {
            "service_id": str(row["service_id"]),
            "controller_id": str(row["controller_id"] or ""),
            "bond_account": str(row["bond_account"] or ""),
            "operating_account": str(row["operating_account"] or ""),
        }
    return out


# ---------------------------------------------------------------------------
# Attestation candidate enumeration
# ---------------------------------------------------------------------------


def load_public_claim_candidates(
    subject_variants: Iterable[str],
    issuer_ids: Iterable[str],
    *,
    as_of_iso: str,
) -> list[dict[str, Any]]:
    """Publicly disclosed claim ids about the subject or issued by its services.

    Only ids and owning case ids are returned; the caller always re-reads the
    statement through ``AttestationService.get_claim("public", ...)`` so the
    public projection and disclosure-time checks stay authoritative.
    """
    subject_vars = sorted({str(v).strip().lower() for v in subject_variants if str(v or "").strip()})
    issuers = sorted({str(v).strip().lower() for v in issuer_ids if str(v or "").strip()})
    if (not subject_vars and not issuers) or not table_exists("attestation_claims") or not table_exists("attestation_cases"):
        return []
    clauses: list[str] = []
    params: list[Any] = [as_of_iso, as_of_iso]
    if subject_vars:
        marks = ",".join("?" for _ in subject_vars)
        clauses.append(f"lower(k.subject_id) IN ({marks})")
        params.extend(subject_vars)
    if issuers:
        marks = ",".join("?" for _ in issuers)
        clauses.append(f"lower(c.issuer_id) IN ({marks})")
        params.extend(issuers)
        clauses.append(f"lower(k.service_id) IN ({marks})")
        params.extend(issuers)
    sql = (
        "SELECT c.claim_id AS claim_id, c.case_id AS case_id, k.subject_id AS case_subject_id, "
        "k.service_id AS case_service_id, k.client_id AS case_client_id, c.issuer_id AS issuer_id "
        "FROM attestation_claims AS c JOIN attestation_cases AS k ON k.case_id = c.case_id "
        "WHERE upper(COALESCE(c.visibility, '')) = 'PUBLIC' "
        "AND c.disclosed_at IS NOT NULL AND c.disclosed_at <= ? "
        "AND c.issued_at <= ? AND (" + " OR ".join(clauses) + ") "
        "ORDER BY c.issued_at ASC, c.claim_id ASC"
    )
    try:
        rows = get_connection().execute(sql, tuple(params)).fetchall()
    except sqlite3.Error:
        return []
    return [_row_dict(row) for row in rows]


def load_case_candidates(
    identities: Iterable[str],
    service_ids: Iterable[str],
    *,
    as_of_iso: str,
) -> list[str]:
    """Case ids that mention the subject identities or linked service ids.

    The caller still authorises every candidate through the public
    ``get_case(observer, case_id)`` entry point; ids for unreadable cases are
    never returned to the caller of the credit-history API.
    """
    values = sorted(
        {
            str(v).strip().lower()
            for v in list(identities) + list(service_ids)
            if str(v or "").strip()
        }
    )
    if not values or not table_exists("attestation_cases"):
        return []
    marks = ",".join("?" for _ in values)
    sql = (
        "SELECT case_id FROM attestation_cases WHERE created_at <= ? AND ("
        f"lower(subject_id) IN ({marks}) OR lower(client_id) IN ({marks}) OR "
        f"lower(fee_payer) IN ({marks}) OR lower(service_id) IN ({marks}) OR "
        f"lower(COALESCE(reviewer_service_id, '')) IN ({marks})) "
        "ORDER BY created_at ASC, case_id ASC"
    )
    params = [as_of_iso] + [v for _ in range(5) for v in values]
    try:
        rows = get_connection().execute(sql, tuple(params)).fetchall()
    except sqlite3.Error:
        return []
    return [str(row["case_id"]) for row in rows]


def load_bond_reservations(
    *,
    case_ids: Iterable[str] | None = None,
    service_ids: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Bond-reservation rows for the selected cases/services (SELECT only)."""
    if not table_exists("attestation_bond_reservations"):
        return []
    cases = [str(c) for c in dict.fromkeys(case_ids or []) if str(c or "").strip()]
    services = [str(s).strip().lower() for s in dict.fromkeys(service_ids or []) if str(s or "").strip()]
    rows: list[Any] = []
    const = get_connection()
    try:
        if cases:
            for start in range(0, len(cases), _CHUNK):
                chunk = cases[start : start + _CHUNK]
                marks = ",".join("?" for _ in chunk)
                rows.extend(
                    const.execute(
                        "SELECT * FROM attestation_bond_reservations "
                        f"WHERE ref_kind = 'CASE' AND ref_id IN ({marks}) "
                        "ORDER BY created_at ASC, reservation_id ASC",
                        tuple(chunk),
                    ).fetchall()
                )
        if services:
            marks = ",".join("?" for _ in services)
            rows.extend(
                const.execute(
                    "SELECT * FROM attestation_bond_reservations "
                    f"WHERE lower(service_id) IN ({marks}) "
                    "ORDER BY created_at ASC, reservation_id ASC",
                    tuple(services),
                ).fetchall()
            )
    except sqlite3.Error:
        return []
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        raw = _row_dict(row)
        rid = str(raw.get("reservation_id") or "")
        if rid in seen:
            continue
        seen.add(rid)
        out.append(raw)
    out.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("reservation_id") or "")))
    return out


# ---------------------------------------------------------------------------
# Ledger / payment timing links (read-only)
# ---------------------------------------------------------------------------


def load_ledger_entries_for_events(event_ids: Iterable[str]) -> list[dict[str, Any]]:
    """Ledger entries whose ``event_id`` equals one of the settlement ids."""
    ids = [str(e) for e in dict.fromkeys(event_ids) if str(e or "").strip()]
    if not ids or not table_exists("ledger_entries"):
        return []
    out: list[dict[str, Any]] = []
    conn = get_connection()
    try:
        for start in range(0, len(ids), _CHUNK):
            chunk = ids[start : start + _CHUNK]
            marks = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT rowid AS ledger_order, entry_id, account_id, asset_type, symbol, delta, event_id, created_at "
                f"FROM ledger_entries WHERE event_id IN ({marks}) ORDER BY rowid ASC",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                out.append(
                    {
                        "ledger_order": int(row["ledger_order"]),
                        "entry_id": str(row["entry_id"]),
                        "account_id": str(row["account_id"]),
                        "asset_type": str(row["asset_type"]).upper(),
                        "symbol": str(row["symbol"]),
                        "delta": float(row["delta"]),
                        "event_id": str(row["event_id"]),
                        "recorded_at": str(row["created_at"]),
                    }
                )
    except sqlite3.Error:
        return []
    out.sort(key=lambda item: (item["ledger_order"], item["entry_id"]))
    return out


def load_ledger_entries_for_accounts(account_ids: Iterable[str]) -> list[dict[str, Any]]:
    """All ledger entries for the given accounts ordered by insert order."""
    ids = [str(a).strip().lower() for a in dict.fromkeys(account_ids) if str(a or "").strip()]
    if not ids or not table_exists("ledger_entries"):
        return []
    out: list[dict[str, Any]] = []
    conn = get_connection()
    try:
        for start in range(0, len(ids), _CHUNK):
            chunk = ids[start : start + _CHUNK]
            marks = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT rowid AS ledger_order, entry_id, account_id, asset_type, symbol, delta, event_id, created_at "
                f"FROM ledger_entries WHERE account_id IN ({marks}) ORDER BY rowid ASC",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                out.append(
                    {
                        "ledger_order": int(row["ledger_order"]),
                        "entry_id": str(row["entry_id"]),
                        "account_id": str(row["account_id"]),
                        "asset_type": str(row["asset_type"]).upper(),
                        "symbol": str(row["symbol"]),
                        "delta": float(row["delta"]),
                        "event_id": str(row["event_id"]),
                        "recorded_at": str(row["created_at"]),
                    }
                )
    except sqlite3.Error:
        return []
    out.sort(key=lambda item: (item["ledger_order"], item["entry_id"]))
    return out


def load_attestation_payment_times(event_ids: Iterable[str]) -> dict[str, str]:
    """``attestation_payments.event_id -> created_at`` for ledger timing."""
    ids = [str(e) for e in dict.fromkeys(event_ids) if str(e or "").strip()]
    if not ids or not table_exists("attestation_payments"):
        return {}
    out: dict[str, str] = {}
    try:
        for start in range(0, len(ids), _CHUNK):
            chunk = ids[start : start + _CHUNK]
            marks = ",".join("?" for _ in chunk)
            rows = get_connection().execute(
                f"SELECT event_id, created_at FROM attestation_payments WHERE event_id IN ({marks})",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                out[str(row["event_id"])] = str(row["created_at"])
    except sqlite3.Error:
        return {}
    return out


def load_event_times_for_ledger_ids(event_ids: Iterable[str]) -> dict[str, str]:
    """Economic time for ledger ``event_id`` values via stored events.

    Matches either an event's own ``event_id`` or a payload
    ``settlement_event_id``.  Earliest matching ``occurred_at`` (then rowid)
    wins, mirroring the explanation read paths.  Ledger ``created_at`` is a
    wall-clock field and is deliberately never used as economic time here.
    """
    ids = [str(e) for e in dict.fromkeys(event_ids) if str(e or "").strip()]
    if not ids or not table_exists("events"):
        return {}
    out: dict[str, str] = {}
    conn = get_connection()

    def _remember(key: str, occurred: str) -> None:
        current = out.get(key)
        if current is None or str(occurred) < current:
            out[key] = str(occurred)

    try:
        for start in range(0, len(ids), _CHUNK):
            chunk = ids[start : start + _CHUNK]
            marks = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT event_id, occurred_at FROM events WHERE event_id IN ({marks})",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                eid = str(row["event_id"])
                if eid in ids:
                    _remember(eid, str(row["occurred_at"]))
            try:
                rows = conn.execute(
                    "SELECT payload_json, occurred_at, rowid FROM events "
                    "WHERE json_valid(payload_json) "
                    "AND json_extract(payload_json, '$.settlement_event_id') IS NOT NULL "
                    f"AND CAST(json_extract(payload_json, '$.settlement_event_id') AS TEXT) IN ({marks}) "
                    "ORDER BY rowid ASC",
                    tuple(chunk),
                ).fetchall()
            except sqlite3.Error:
                # JSON1 unavailable: fall back to a Python scan of event payloads.
                all_rows = conn.execute(
                    "SELECT payload_json, occurred_at, rowid FROM events ORDER BY rowid ASC"
                ).fetchall()
                wanted = set(chunk)
                rows = []
                for row in all_rows:
                    payload = _decode_json_obj(row["payload_json"])
                    sid = str(payload.get("settlement_event_id") or "")
                    if sid in wanted:
                        rows.append(row)
            for row in rows:
                payload = _decode_json_obj(row["payload_json"])
                sid = str(payload.get("settlement_event_id") or "")
                if sid in ids:
                    _remember(sid, str(row["occurred_at"]))
    except sqlite3.Error:
        return {}
    return out


__all__ = [
    "table_exists",
    "logical_event_type",
    "load_service_events",
    "load_contract_candidates",
    "load_contract_events",
    "load_contract_proposals",
    "load_service_accounts",
    "load_public_claim_candidates",
    "load_case_candidates",
    "load_bond_reservations",
    "load_ledger_entries_for_events",
    "load_ledger_entries_for_accounts",
    "load_attestation_payment_times",
    "load_event_times_for_ledger_ids",
]
