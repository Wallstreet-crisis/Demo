from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timezone
from typing import Iterable
from ifrontier.infra.sqlite import rights as rights_db
from ifrontier.infra.sqlite.contracts import get_contract as get_contract_record
from ifrontier.infra.sqlite.db import get_connection
from ifrontier.services.game_time import economic_now, parse_time_utc
from .access import contract_readable_by as _contract_readable_by


SCHEMA_VERSION = "economic_explanation.v1"
_EPS = 1e-9
_UNIT_BY_ASSET = {"CASH": "credit", "EQUITY": "share", "RIGHT": "credential"}
_COMPARE_OPS = {"==", "!=", ">", ">=", "<", "<="}
_FLIP_OP = {"<": ">", ">": "<", "<=": ">=", ">=": "<=", "==": "==", "!=": "!="}
_RULE_EVENT = "contract.rule_executed"
_CREATED_EVENT = "contract.created"
_SETTLED_EVENT = "contract.settled"
_DEFAULTED_EVENT = "contract.defaulted"
_SIGNED_EVENT = "contract.signed"
_ACTIVATED_EVENT = "contract.activated"


# ---------------------------------------------------------------------------
# Small safe helpers
# ---------------------------------------------------------------------------


def _norm(value: Any) -> str:
    return str(value or "").strip().lower()


def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    try:
        return parse_time_utc(value)
    except (TypeError, ValueError):
        return None


def _iso(value: Any) -> Optional[str]:
    dt = value if isinstance(value, datetime) else _parse_dt(value)
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _canonical(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return ""


def _unit_for(asset_type: str) -> str:
    return _UNIT_BY_ASSET.get(str(asset_type or "").upper(), "unit")


def _fmt(value: Any) -> str:
    number = _finite(value)
    if number is None:
        return "未知"
    if abs(number) < _EPS:
        return "0"
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return f"{number:.6f}".rstrip("0").rstrip(".")


def _fmt_asset(asset_type: str, symbol: str, quantity: Any) -> str:
    asset = str(asset_type or "").upper()
    if asset == "CASH":
        return f"{_fmt(quantity)} 信用点"
    if asset == "EQUITY":
        return f"{_fmt(quantity)} 股（{symbol}）"
    if asset == "RIGHT":
        return f"{_fmt(quantity)} 份权利凭证（{symbol}）"
    return f"{_fmt(quantity)} {asset or '单位'}（{symbol}）"


def _logical_event_type(raw: Any) -> str:
    text = str(raw or "").strip()
    if text.startswith("EventType."):
        text = text[len("EventType.") :]
    text = text.lower()
    # Canonical event names are namespace.name (e.g. contract.rule_executed).
    # Persisted EventType spellings use namespace_NAME; only the first
    # underscore separates namespace from name and must become a dot.
    if "_" in text and "." not in text:
        text = text.replace("_", ".", 1)
    return text


def _table_exists(name: str) -> bool:
    try:
        row = get_connection().execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (str(name),)
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _sort_key_number(value: Any) -> float:
    number = _finite(value)
    return number if number is not None else 0.0


def _as_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"true", "1", "yes"}:
        return True
    if text in {"false", "0", "no"}:
        return False
    return None


# ---------------------------------------------------------------------------
# Generic denial / redaction envelopes
# ---------------------------------------------------------------------------


def _empty_rights() -> Dict[str, Any]:
    return {"transfers": [], "referenced": [], "events": [], "usage": {"used_events": [], "attributed_to_this_execution": False}}


def _denial(explanation: str, observer: Any, *, as_of: Any = None) -> Dict[str, Any]:
    """One generic refusal for "not found" and "not authorised".

    The body never contains the target id, parties, amounts or evidence
    existence.  That makes the refusal useless as an existence oracle.
    """

    return {
        "schema": SCHEMA_VERSION,
        "explanation": explanation,
        "audience": "private",
        "observer": str(observer) if observer is not None else None,
        "as_of": _iso(as_of) if as_of is not None else None,
        "status": "denied",
        "summary": "无法提供该说明：观察者无权查看，或目标不存在。",
        "changes": [],
        "rights": _empty_rights(),
        "obligations": {
            "known": [],
            "unknown": [{"code": "not_available", "message": "没有可展示的义务证据。"}],
            "independent_debt": {
                "status": "unknown",
                "amount": None,
                "claim": "not_asserted",
                "reason": "无权查看或目标不存在。",
            },
        },
        "unknowns": [
            {
                "code": "not_available",
                "message": "无权查看或目标不存在；不披露证据是否存在。",
            }
        ],
        "evidence": [],
        "coverage": {
            "complete": False,
            "full_historical_evidence": False,
            "degraded": True,
            "missing": ["not_available"],
            "notes": ["为防侧信道，拒绝结果与目标存在与否无关。"],
        },
        "assertions": {
            "can_claim_money_arrived": False,
            "can_claim_rights_transferred": False,
            "can_claim_right_used": False,
            "can_claim_still_owed": False,
        },
    }


def _public_redaction(explanation: str, *, as_of: Any = None) -> Dict[str, Any]:
    body = _denial(explanation, "public", as_of=as_of)
    body["audience"] = "public"
    body["status"] = "redacted"
    body["summary"] = "公开视图不提供逐笔交易或私人条款；请查看公开历史。"
    return body


# ---------------------------------------------------------------------------
# Event / ledger / right row loaders (SELECT only)
# ---------------------------------------------------------------------------


def _event_from_row(row: Any) -> Dict[str, Any]:
    raw_type = str(row["event_type"] or "")
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except (TypeError, ValueError):
        payload = {}
    try:
        actor = json.loads(row["actor_json"] or "{}")
    except (TypeError, ValueError):
        actor = {}
    try:
        commit_order = int(row["commit_order"])
    except (TypeError, ValueError, IndexError, KeyError):
        commit_order = None
    return {
        "commit_order": commit_order,
        "event_id": str(row["event_id"]),
        "event_type": raw_type,
        "logical_type": _logical_event_type(raw_type),
        "occurred_at": str(row["occurred_at"]),
        "occurred_dt": _parse_dt(row["occurred_at"]),
        "contract_id": row["contract_id"] if "contract_id" in row.keys() else None,
        "correlation_id": row["correlation_id"] if "correlation_id" in row.keys() else None,
        "causation_id": row["causation_id"] if "causation_id" in row.keys() else None,
        "actor": actor if isinstance(actor, dict) else {},
        "payload": payload if isinstance(payload, dict) else {},
    }


_EVENT_SELECT = (
    "SELECT rowid AS commit_order, event_id, event_type, occurred_at, correlation_id, "
    "causation_id, actor_json, payload_json, contract_id FROM events "
)


def _query_events(where: str = "", params: Sequence[Any] = (), order: str = "ORDER BY rowid ASC") -> List[Dict[str, Any]]:
    if not _table_exists("events"):
        return []
    try:
        rows = get_connection().execute(
            f"{_EVENT_SELECT}{where} {order}", tuple(params)
        ).fetchall()
    except sqlite3.Error:
        return []
    return [_event_from_row(row) for row in rows]


def _load_contract_events(contract_id: str) -> List[Dict[str, Any]]:
    return _query_events("WHERE contract_id = ?", (str(contract_id),))


def _load_all_events() -> List[Dict[str, Any]]:
    return _query_events()


_EVENT_ID_CHUNK = 400  # stay below SQLite's legacy 999-variable limit


def _settlement_lookup_texts(settlement_event_id: Any) -> List[str]:
    """Text forms the legacy ``str(payload[...])`` comparison could produce.

    JSON strings/numeric ids are covered by their text form.  JSON booleans
    are stringified by Python as ``True``/``False`` while SQLite stores them
    as 1/0, so add those index values when the requested id is ``True`` or
    ``False``; the caller's exact Python comparison still decides the match.
    Object/array settlement ids (stringified with Python repr) are not
    expressible as an index lookup; the settlement read path falls back to a
    full scan when its targeted lookup finds nothing but ledger rows exist.
    """

    text = str(settlement_event_id)
    values = [text]
    if text == "True":
        values.append("1")
    elif text == "False":
        values.append("0")
    return values


def _settlement_id_unindexable(settlement_event_id: Any) -> bool:
    """Whether ``str(payload[...])`` could produce an id the index cannot hold.

    JSON objects/lists stringify to Python container reprs (``"{'a': 1}"`` /
    ``"[1, 2]"``), and extreme floats render in scientific notation whose
    Python text can differ from SQLite's ``CAST(... AS TEXT)``.  Such ids are
    not expressible as an index lookup, so callers fall back to the full scan
    when the targeted lookup cannot resolve them.  Normal UUID/path/string ids
    return False.
    """

    key = str(settlement_event_id) if settlement_event_id is not None else ""
    if (key.startswith("{") and key.endswith("}")) or (
        key.startswith("[") and key.endswith("]")
    ):
        return True
    lowered = key.lower()
    if lowered in {"nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"}:
        return True
    if "e+" in lowered or "e-" in lowered:
        mantissa = lowered.split("e", 1)[0].lstrip("+-")
        if mantissa.replace(".", "", 1).isdigit():
            return True
    return False


def _query_events_by_settlement_event_id(settlement_event_id: str) -> List[Dict[str, Any]]:
    """Events whose payload ``settlement_event_id`` matches (targeted query).

    This replaces a full ``events`` scan for ``explain_settlement_event`` and
    the account-period economic time map.  The partial expression index
    ``idx_events_settlement_event_id`` (created by ``init_schema``) stores the
    same text that the legacy ``str(payload[...])`` comparison produced, so
    normal string ids, numeric ids and the different event-type spellings are
    all returned and then filtered by the caller exactly as before.

    ``sqlite3.Error`` (e.g. a build without JSON1, or a room whose events table
    predates ``payload_json``) is deliberately not swallowed here: callers
    fall back to ``_load_all_events()`` plus the original Python filter, which
    is the pre-optimisation behaviour.  Malformed JSON is excluded by
    ``json_valid`` because the legacy parser turned it into ``{}`` (no
    settlement link); a plain SQL scan is used automatically when the index
    is missing, so results do not depend on the index existing.
    """

    if not _table_exists("events"):
        return []
    values = _settlement_lookup_texts(settlement_event_id)
    marks = ",".join("?" for _ in values)
    rows = get_connection().execute(
        f"{_EVENT_SELECT}WHERE json_valid(payload_json) "
        "AND json_extract(payload_json, '$.settlement_event_id') IS NOT NULL "
        f"AND CAST(json_extract(payload_json, '$.settlement_event_id') AS TEXT) IN ({marks}) "
        "ORDER BY rowid ASC",
        tuple(values),
    ).fetchall()
    return [_event_from_row(row) for row in rows]


def _event_rows_by_event_ids(event_ids: Iterable[str]) -> List[Dict[str, Any]]:
    """Load only the event rows for the given ``event_id`` values.

    Uses the ``events(event_id)`` primary-key index in bounded IN batches.
    Ordering across batches is irrelevant for the id map (ids are unique); the
    caller never relies on it.
    """

    ids = list(dict.fromkeys(str(value) if value is not None else "" for value in event_ids))
    if not ids or not _table_exists("events"):
        return []
    rows: List[Any] = []
    for start in range(0, len(ids), _EVENT_ID_CHUNK):
        chunk = ids[start : start + _EVENT_ID_CHUNK]
        marks = ",".join("?" for _ in chunk)
        rows.extend(
            get_connection().execute(
                f"{_EVENT_SELECT}WHERE event_id IN ({marks}) ORDER BY rowid ASC",
                tuple(chunk),
            ).fetchall()
        )
    return [_event_from_row(row) for row in rows]


def _event_rows_by_settlement_event_ids(settlement_ids: Iterable[str]) -> List[Dict[str, Any]]:
    """Load only events whose payload links to the given settlement event ids.

    Each settlement id always stays inside one batch, so rows for one id keep
    ``rowid`` order (matters only for the "earliest occurred_at wins" tie-break
    of ``_event_economic_time_maps``).  Same fallback contract as
    ``_query_events_by_settlement_event_id``.
    """

    ids = list(
        dict.fromkeys(
            str(value) if value is not None else ""
            for value in settlement_ids
            if value is not None and str(value) != ""
        )
    )
    if not ids or not _table_exists("events"):
        return []
    lookup_texts: List[str] = []
    for value in ids:
        for text in _settlement_lookup_texts(value):
            if text not in lookup_texts:
                lookup_texts.append(text)
    rows: List[Any] = []
    for start in range(0, len(lookup_texts), _EVENT_ID_CHUNK):
        chunk = lookup_texts[start : start + _EVENT_ID_CHUNK]
        marks = ",".join("?" for _ in chunk)
        rows.extend(
            get_connection().execute(
                f"{_EVENT_SELECT}WHERE json_valid(payload_json) "
                "AND json_extract(payload_json, '$.settlement_event_id') IS NOT NULL "
                f"AND CAST(json_extract(payload_json, '$.settlement_event_id') AS TEXT) IN ({marks}) "
                "ORDER BY rowid ASC",
                tuple(chunk),
            ).fetchall()
        )
    return [_event_from_row(row) for row in rows]


def _event_actor_id(event: Dict[str, Any]) -> Optional[str]:
    actor = event.get("actor") or {}
    value = actor.get("user_id") or actor.get("agent_id")
    return str(value) if value else None


def _payload_text(payload: Dict[str, Any], key: str) -> Optional[str]:
    value = payload.get(key)
    if value is None:
        return None
    return str(value)


def _event_occurred_iso(event: Dict[str, Any]) -> Optional[str]:
    return _iso(event.get("occurred_at"))


def _event_summary(event: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "event_id": event["event_id"],
        "event_type": event["logical_type"],
        "occurred_at": event.get("occurred_at"),
        "commit_order": event.get("commit_order"),
        "actor": _event_actor_id(event),
    }


def _ledger_entries_for_event(event_id: str) -> List[Dict[str, Any]]:
    if not event_id or not _table_exists("ledger_entries"):
        return []
    try:
        rows = get_connection().execute(
            "SELECT rowid AS ledger_order, entry_id, account_id, asset_type, symbol, delta, event_id, created_at "
            "FROM ledger_entries WHERE event_id = ? ORDER BY rowid ASC",
            (str(event_id),),
        ).fetchall()
    except sqlite3.Error:
        return []
    out: List[Dict[str, Any]] = []
    for row in rows:
        delta = _finite(row["delta"])
        out.append(
            {
                "ledger_order": int(row["ledger_order"]),
                "entry_id": str(row["entry_id"]),
                "account_id": str(row["account_id"]),
                "asset_type": str(row["asset_type"]).upper(),
                "symbol": str(row["symbol"]),
                "delta": delta if delta is not None else 0.0,
                "event_id": str(row["event_id"]),
                "recorded_at": str(row["created_at"]),
            }
        )
    return out


def _ledger_entries_for_account(account_id: str) -> List[Dict[str, Any]]:
    if not _table_exists("ledger_entries"):
        return []
    try:
        rows = get_connection().execute(
            "SELECT rowid AS ledger_order, entry_id, account_id, asset_type, symbol, delta, event_id, created_at "
            "FROM ledger_entries WHERE account_id = ? ORDER BY rowid ASC",
            (str(account_id),),
        ).fetchall()
    except sqlite3.Error:
        return []
    out = []
    for row in rows:
        delta = _finite(row["delta"])
        out.append(
            {
                "ledger_order": int(row["ledger_order"]),
                "entry_id": str(row["entry_id"]),
                "account_id": str(row["account_id"]),
                "asset_type": str(row["asset_type"]).upper(),
                "symbol": str(row["symbol"]),
                "delta": delta if delta is not None else 0.0,
                "event_id": str(row["event_id"]),
                "recorded_at": str(row["created_at"]),
            }
        )
    return out


def _all_right_events() -> List[Dict[str, Any]]:
    if not _table_exists("right_events"):
        return []
    try:
        rows = get_connection().execute(
            "SELECT rowid AS right_order, * FROM right_events ORDER BY rowid ASC"
        ).fetchall()
    except sqlite3.Error:
        return []
    return [dict(row) for row in rows]


_RIGHT_EVENT_FALLBACK_PREDICATE = (
    "(from_holder IS NOT NULL AND trim(from_holder) GLOB '*[^ -~]*') "
    "OR (to_holder IS NOT NULL AND trim(to_holder) GLOB '*[^ -~]*') "
    "OR (holder_id IS NOT NULL AND trim(holder_id) GLOB '*[^ -~]*') "
    "OR (actor_id IS NOT NULL AND trim(actor_id) GLOB '*[^ -~]*')"
)

_RIGHT_EVENT_ACCOUNT_WHERE = (
    "WHERE lower(trim(COALESCE(from_holder, ''))) = ? "
    "OR lower(trim(COALESCE(to_holder, ''))) = ? "
    "OR lower(trim(COALESCE(holder_id, ''))) = ? "
    "OR lower(trim(COALESCE(actor_id, ''))) = ? "
)


def _right_events_for_account(account_id: Any) -> List[Dict[str, Any]]:
    """Raw ``right_events`` rows that may involve one account (targeted query).

    The query uses ``idx_right_events_*_norm`` (multi-index OR) and returns the
    same row shape as ``_all_right_events``.  Exact Python filtering still
    happens in ``_account_rights_view``.  To keep results identical to the
    previous full-table scan for unusual/corrupt data, a full scan is used
    when:

    * the normalised account id is empty or not printable ASCII (Python
      ``lower()``/``strip()`` may fold non-ASCII differently from SQLite), or
    * any row has non-printable/non-ASCII characters in the four holder
      fields after trimming spaces (``idx_right_events_non_ascii`` makes this
      check cheap in normal rooms), or
    * the SQL lookup itself fails (old table shape, missing functions).

    A missing index alone does not change correctness: the same SQL simply
    scans ``right_events`` and returns the same superset.
    """

    target = _norm(account_id)
    if not target or not target.isascii():
        return _all_right_events()
    if not _table_exists("right_events"):
        return []
    try:
        fallback = get_connection().execute(
            f"SELECT 1 FROM right_events WHERE {_RIGHT_EVENT_FALLBACK_PREDICATE} LIMIT 1"
        ).fetchone()
        if fallback is not None:
            return _all_right_events()
        rows = get_connection().execute(
            "SELECT rowid AS right_order, * FROM right_events "
            f"{_RIGHT_EVENT_ACCOUNT_WHERE}ORDER BY rowid ASC",
            (target, target, target, target),
        ).fetchall()
    except sqlite3.Error:
        return _all_right_events()
    return [dict(row) for row in rows]


def _right_events_for_credential(credential_id: str) -> List[Dict[str, Any]]:
    try:
        events = rights_db.list_right_events(str(credential_id))
    except Exception:
        return []
    return [dict(event) for event in events]


def _right_row(credential_id: str) -> Optional[Dict[str, Any]]:
    try:
        row = rights_db.get_right_row(str(credential_id))
    except Exception:
        return None
    return dict(row) if row else None


def _right_status_after_event(event_type: str) -> str:
    name = str(event_type or "").upper()
    mapping = {
        "ISSUED": "ACTIVE",
        "TRANSFERRED": "ACTIVE",
        "LOCKED": "LOCKED",
        "LOCK_RELEASED": "ACTIVE",
        "USED": "USED",
        "CANCELLED": "CANCELLED",
        "EXPIRED": "EXPIRED",
    }
    return mapping.get(name, "UNKNOWN")


def _right_projection_at(credential_id: str, at: Any) -> Dict[str, Any]:
    """Read-only view of one credential at ``at`` (no expiry writes)."""

    cid = str(credential_id)
    at_dt = _parse_dt(at) if at is not None else economic_now()
    row = _right_row(cid)
    events = _right_events_for_credential(cid)
    included: List[Dict[str, Any]] = []
    for event in events:
        occurred = _parse_dt(event.get("occurred_at"))
        if occurred is None:
            if at is None:
                included.append(event)
            continue
        if at is None or occurred <= at_dt:
            included.append(event)

    holder: Optional[str] = None
    status = "UNKNOWN"
    version: Optional[int] = None
    basis = "right_events"
    for event in included:
        etype = str(event.get("event_type") or "").upper()
        version_raw = event.get("version")
        version = int(version_raw) if version_raw is not None else version
        if etype == "ISSUED":
            holder = str(event.get("to_holder") or event.get("holder_id") or "") or None
        elif etype == "TRANSFERRED":
            holder = str(event.get("to_holder") or "") or None
        elif etype in {"LOCK_RELEASED", "LOCKED"}:
            # holder does not change on lock/release
            pass
        status = _right_status_after_event(etype)

    if not included and row is not None and at is None:
        holder = str(row.get("holder_id") or "") or None
        status = str(row.get("status") or "UNKNOWN")
        version = int(row.get("version") or 0)
        basis = "current_right_row_only"
    elif not included and at is not None:
        basis = "no_right_event_at_or_before_cutoff"
        if row is not None:
            # Immutable-ish descriptive fields are safe; holder/status are not proven at cutoff.
            pass

    expires_at = row.get("expires_at") if row else None
    expires_dt = _parse_dt(expires_at)
    expired = bool(expires_dt is not None and at_dt is not None and expires_dt <= at_dt)
    effective_status = status
    if expired and status in {"ACTIVE", "LOCKED"}:
        effective_status = "EXPIRED"
    valid = effective_status == "ACTIVE" and not expired
    kind = str(row.get("kind")) if row and row.get("kind") is not None else None
    issuer = str(row.get("issuer_id")) if row and row.get("issuer_id") is not None else None
    return {
        "credential_id": cid,
        "kind": kind,
        "issuer_id": issuer,
        "holder_id": holder,
        "status": effective_status,
        "persisted_status": str(row.get("status")) if row and row.get("status") is not None else None,
        "version": version,
        "expires_at": expires_at,
        "expired": expired,
        "valid": valid,
        "at": _iso(at_dt),
        "basis": basis,
        "read_only": True,
        "note": (
            "到期状态是按截止点对 right_events/expires_at 的只读投影，未写 rights/right_events；"
            "若没有到期事件，persisted_status 可能仍是 ACTIVE。"
        ),
    }


# ---------------------------------------------------------------------------
# Contract context and authorisation
# ---------------------------------------------------------------------------


def _contract_context(contract_id: str) -> Tuple[Optional[Any], List[Dict[str, Any]]]:
    cid = str(contract_id or "").strip()
    row = None
    if cid:
        try:
            row = get_contract_record(cid)
        except Exception:
            row = None
    events = _load_contract_events(cid) if cid else []
    return row, events


def _contract_authorised(
    observer: Any,
    row: Any,
    events: Sequence[Dict[str, Any]],
) -> bool:
    """Readability follows current contract standing, not historical actors.

    See ``explanations.access.contract_readable_by``.  A historical
    ``invited_by``/``terminated_by``/actor is not granted access merely by
    having touched the contract; current parties, required/signed signers,
    invited parties and the creator are, and invitees may read the terms while
    deciding whether to sign.  A missing contract row falls back to the
    archived lifecycle identities (never arbitrary event actors).
    """

    if row is not None:
        return _contract_readable_by(observer, getattr(row, "contract_id", None), row=row, events=events)
    return _contract_readable_by(observer, None, events=events)


def _normalise_denial_for_observer(
    explanation: str,
    observer: Any,
    as_of: Any,
    *,
    audience: str = "private",
) -> Dict[str, Any]:
    if audience != "private":
        return _public_redaction(explanation, as_of=as_of)
    return _denial(explanation, observer, as_of=as_of)


# ---------------------------------------------------------------------------
# Terms version timeline (CONTRACT_CREATED + approved AMEND proposals)
# ---------------------------------------------------------------------------
